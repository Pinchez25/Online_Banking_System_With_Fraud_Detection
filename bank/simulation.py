"""Scripted scenarios that drive real transactions through the screening pipeline,
for smoke tests, demos and seeding. Nothing here fakes a fraud decision."""
from __future__ import annotations

import secrets
import time
import uuid
from collections.abc import Iterable
from contextlib import contextmanager
from datetime import date
from decimal import Decimal

from django.test.utils import override_settings

from accounts.models import KYC, User
from bank.ledger import TransactionType as T
from bank.models import BankAccount, Transaction
from bank.services.onboarding import approve_kyc, submit_kyc
from bank.services.transactions import request_transaction
from Online_Banking_System.celery import app as celery_app


class PipelineTimeout(RuntimeError):
    pass


def kyc_details(**overrides) -> dict:
    """Plausible KYC answers with a fresh ID number and KRA PIN."""
    digits = "".join(secrets.choice("0123456789") for _ in range(9))
    return {"id_type": KYC.IdType.NATIONAL_ID, "id_number": digits[:8], "kra_pin": f"A{digits}Z",
            "date_of_birth": date(1990, 1, 1), "occupation": "Teacher", "employer": "",
            "source_of_funds": KYC.SourceOfFunds.SALARY, "monthly_income": KYC.Income.UP_TO_100K,
            "is_pep": False, "first_account_type": BankAccount.Type.SAVINGS, **overrides}


def sign_up(username: str, *, password: str | None = None, kyc: dict | None = None, **fields) -> User:
    """A new customer who has submitted KYC, still waiting for review."""
    customer = User.objects.create_user(
        username=username, email=f"{username}@example.com", password=password or uuid.uuid4().hex, **fields,
    )
    submit_kyc(customer, details=kyc_details(**(kyc or {})),
               contact={"phone_number": "+254700000000", "address": "1 Moi Avenue", "city": "Nairobi"})
    return customer


def open_account(username: str, *, balance="0", password: str | None = None, kyc: dict | None = None,
                 **fields) -> BankAccount:
    """A new, verified customer and their first bank account, holding `balance`."""
    customer = sign_up(username, password=password, kyc=kyc, **fields)
    account = approve_kyc(customer.kyc)
    account.balance = Decimal(balance)
    account.save(update_fields=["balance"])
    return account


def await_screening(transactions: Iterable[Transaction], timeout: float) -> float:
    """Block until none of `transactions` is still in fraud screening; returns seconds waited."""
    ids, started = [txn.pk for txn in transactions], time.monotonic()
    while Transaction.objects.filter(pk__in=ids, status=Transaction.Status.SCREENING).exists():
        if time.monotonic() - started > timeout:
            raise PipelineTimeout(f"Transactions still in screening after {timeout:.0f}s. Is the pipeline running "
                                  "(honcho start), or pass --in-process?")
        time.sleep(0.25)
    return time.monotonic() - started


@contextmanager
def run_in_process():
    """Screen in this process (inline bus, eager Celery) instead of through Kafka and the workers."""
    previous = celery_app.conf.task_always_eager, celery_app.conf.task_eager_propagates
    celery_app.conf.task_always_eager = celery_app.conf.task_eager_propagates = True
    try:
        with override_settings(EVENT_BUS="inline"):
            yield
    finally:
        celery_app.conf.task_always_eager, celery_app.conf.task_eager_propagates = previous


def account_takeover(victim: BankAccount, mule: BankAccount, *, timeout: float) -> Transaction:
    """The victim's entire balance goes to a new, empty account: PaySim's signature fraud,
    which the trained model scores as fraud."""
    transfer = request_transaction(account=victim, txn_type=T.TRANSFER, amount=victim.balance, recipient=mule)
    await_screening([transfer], timeout)
    return transfer


def mule_cash_out(victim: BankAccount, mule: BankAccount, *, timeout: float) -> Transaction:
    """A mule network caught by behavioural rules alone: the mule collects many payments, the
    victim receives funds, makes a burst of small withdrawals, then sends nearly everything to
    the mule. Fires velocity, account drain, pass-through, new-payee and mule fan-in together."""
    fan_in = [request_transaction(account=mule, txn_type=T.DEPOSIT, amount="1000") for _ in range(10)]
    await_screening(fan_in, timeout)

    inflow = [request_transaction(account=victim, txn_type=T.DEPOSIT, amount=victim.balance)]
    burst = [request_transaction(account=victim, txn_type=T.WITHDRAWAL, amount="100") for _ in range(5)]
    await_screening(inflow + burst, timeout)

    transfer = request_transaction(account=victim, txn_type=T.TRANSFER, amount=victim.balance * Decimal("0.98"),
                                   recipient=mule)
    await_screening([transfer], timeout)
    return transfer


SCENARIOS = {"takeover": account_takeover, "mule": mule_cash_out}
