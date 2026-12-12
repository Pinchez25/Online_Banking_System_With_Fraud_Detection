"""Scripted scenarios that drive real transactions through the screening pipeline,
for smoke tests, demos and seeding. Nothing here fakes a fraud decision."""
from __future__ import annotations

import io
import secrets
import time
import uuid
from collections.abc import Iterable
from contextlib import contextmanager
from datetime import date
from decimal import Decimal

from django.core.files.base import ContentFile
from django.test.utils import override_settings
from PIL import Image, ImageDraw

from accounts.models import KYC, Profile, User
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


def sample_documents(name: str) -> dict:
    """Placeholder ID scans and a selfie, clearly marked as samples."""
    def picture(label: str, colour: str) -> ContentFile:
        image = Image.new("RGB", (640, 400), colour)
        draw = ImageDraw.Draw(image)
        draw.text((32, 32), f"SAMPLE {label}", fill="white")
        draw.text((32, 64), name, fill="white")
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG")
        return ContentFile(buffer.getvalue(), name=f"{label.lower().replace(' ', '-')}.jpg")

    return {"id_front": picture("ID FRONT", "#1f5f4a"), "id_back": picture("ID BACK", "#2b4c7e"),
            "selfie": picture("SELFIE", "#8a6415")}


def unused_phone_number() -> str:
    """A valid Kenyan mobile number that no customer has yet."""
    taken = {phone.as_e164 for phone in Profile.objects.exclude(phone_number=None).values_list("phone_number", flat=True)}
    return next(number for n in range(1, 10**8) if (number := f"+2547{n:08d}") not in taken)


def sign_up(username: str, *, password: str | None = None, kyc: dict | None = None, documents: bool = False,
            **fields) -> User:
    """A new customer who has submitted KYC, still waiting for review. With `documents`, the KYC
    carries sample uploads (which needs object storage)."""
    customer = User.objects.create_user(
        username=username, email=f"{username}@example.com", password=password or uuid.uuid4().hex, **fields,
    )
    details = kyc_details(**(kyc or {}))
    if documents:
        details |= sample_documents(customer.get_full_name() or username)
    submit_kyc(customer, details=details,
               contact={"phone_number": unused_phone_number(), "address": "1 Moi Avenue", "city": "Nairobi"})
    return customer


def open_account(username: str, *, balance="0", password: str | None = None, kyc: dict | None = None,
                 documents: bool = False, **fields) -> BankAccount:
    """A new, verified customer and their first bank account, holding `balance`."""
    customer = sign_up(username, password=password, kyc=kyc, documents=documents, **fields)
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
