"""The rules two holders share a joint account by.

Its mandate says who signs for money leaving it: either holder alone, both together, or either up to a
limit and both above it. A payment that needs both waits for the other holder, who approves it (it then
goes to fraud screening like any other) or declines it; the holder who asked can cancel it meanwhile.

Either holder may make the mandate stricter at once, since that only protects them both. Making it
looser needs the other holder to agree.
"""
from __future__ import annotations

import logging
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.db.models import QuerySet
from django.utils import timezone
from django.utils.translation import gettext as _

from accounts.models import User
from bank.models import AccountHolder, BankAccount, Notification, Transaction
from bank.products import Mandate, is_stricter
from bank.services.notifications import create_alert
from bank.services.transactions import ensure_can_pay, ensure_can_receive, submit_for_screening
from institution.services import format_money

logger = logging.getLogger(__name__)


class JointAccountError(Exception):
    """Something the holder can understand and act on."""


def _name(customer: User) -> str:
    return customer.get_full_name() or customer.username


def other_holders(account_id, customer: User) -> list:
    """The ids of the account's holders other than `customer`."""
    return list(AccountHolder.objects.filter(account_id=account_id).exclude(customer_id=customer.pk)
                .values_list("customer_id", flat=True))


def tell(customer_ids, *, title: str, body: str, level=Notification.Level.INFO) -> None:
    for customer_id in customer_ids:
        create_alert(recipient_id=customer_id, title=title, body=body, level=level)


def _payments_waiting() -> QuerySet[Transaction]:
    return (Transaction.objects.filter(status=Transaction.Status.AWAITING_CO_HOLDER)
            .select_related("account", "recipient", "requested_by").order_by("date"))


def waiting_for(customer: User) -> QuerySet[Transaction]:
    """Payments another holder asked for that need `customer` to sign."""
    return _payments_waiting().filter(account__holdings__customer=customer).exclude(requested_by=customer)


def waiting_on_others(customer: User) -> QuerySet[Transaction]:
    """Payments `customer` asked for that wait for the other holder."""
    return _payments_waiting().filter(requested_by=customer)


def _lock_waiting(txn: Transaction) -> Transaction:
    txn = (Transaction.objects.select_for_update(of=("self",)).select_related("requested_by")
           .filter(pk=txn.pk).first())
    if txn is None or txn.status != Transaction.Status.AWAITING_CO_HOLDER:
        raise JointAccountError(_("This payment has already moved on."))
    return txn


def is_other_holder(account_id, asked_by_id, customer: User) -> bool:
    """`customer` holds the account and is not the holder who asked."""
    return asked_by_id != customer.pk and AccountHolder.objects.filter(account_id=account_id, customer=customer).exists()


def _ensure_other_holder(txn: Transaction, customer: User) -> None:
    if not is_other_holder(txn.account_id, txn.requested_by_id, customer):
        raise JointAccountError(_("Only the account's other holder can answer this payment."))


def co_sign(txn: Transaction, customer: User) -> Transaction:
    """The other holder approves: the payment is checked again as if new, then goes to fraud screening."""
    with transaction.atomic():
        txn = _lock_waiting(txn)
        _ensure_other_holder(txn, customer)
        sender = BankAccount.objects.select_for_update().get(pk=txn.account_id)
        recipient = BankAccount.objects.get(pk=txn.recipient_id) if txn.recipient_id else None
        if recipient is not None:
            ensure_can_receive(sender, recipient)
        ensure_can_pay(sender, txn.type, txn.amount)

        txn.status = Transaction.Status.SCREENING
        txn.co_signed_by, txn.co_signed_at = customer, timezone.now()
        txn.save(update_fields=["status", "co_signed_by", "co_signed_at"])
        submit_for_screening(txn, sender=sender, recipient=recipient)
        tell([txn.requested_by_id], title="Payment approved by your co-holder",
              body=f"{_name(customer)} approved the {txn.get_type_display().lower()} of {format_money(txn.amount)} "
                   f"(ref {txn.transaction_id}). It is being screened and will then go for approval.")
    logger.info("Transaction %s co-signed by %s", txn.transaction_id, customer.pk)
    return txn


def decline(txn: Transaction, customer: User) -> Transaction:
    with transaction.atomic():
        txn = _lock_waiting(txn)
        _ensure_other_holder(txn, customer)
        txn.status = Transaction.Status.REJECTED
        txn.save(update_fields=["status"])
        tell([txn.requested_by_id], title="Payment declined by your co-holder",
              body=f"{_name(customer)} declined the {txn.get_type_display().lower()} of {format_money(txn.amount)} "
                   f"(ref {txn.transaction_id}). No money moved.", level=Notification.Level.WARNING)
    return txn


def cancel(txn: Transaction, customer: User) -> Transaction:
    """The holder who asked withdraws a payment the other has not answered yet."""
    with transaction.atomic():
        txn = _lock_waiting(txn)
        if txn.requested_by_id != customer.pk:
            raise JointAccountError(_("Only the holder who asked for this payment can cancel it."))
        txn.status = Transaction.Status.CANCELLED
        txn.save(update_fields=["status"])
        tell(other_holders(txn.account_id, customer), title="Payment cancelled",
              body=f"{_name(customer)} cancelled the {txn.get_type_display().lower()} of "
                   f"{format_money(txn.amount)} (ref {txn.transaction_id}) that was waiting for you.")
    return txn


def answer_by() -> timedelta:
    """How long the other holder has to answer before a payment or loan application lapses."""
    return timedelta(hours=settings.JOINT_ACCOUNTS["CO_SIGN_HOURS"])


def expire_unanswered() -> int:
    """Cancel payments the other holder left unanswered too long; returns how many."""
    stale = Transaction.objects.filter(status=Transaction.Status.AWAITING_CO_HOLDER,
                                       date__lt=timezone.now() - answer_by())
    count = 0
    for txn_id in stale.values_list("pk", flat=True):
        with transaction.atomic():
            txn = (Transaction.objects.select_for_update().filter(pk=txn_id, status=Transaction.Status.AWAITING_CO_HOLDER)
                   .first())
            if txn is None:
                continue
            txn.status = Transaction.Status.CANCELLED
            txn.save(update_fields=["status"])
            tell(AccountHolder.objects.filter(account_id=txn.account_id).values_list("customer_id", flat=True),
                 title="Payment lapsed",
                 body=f"The {txn.get_type_display().lower()} of {format_money(txn.amount)} (ref {txn.transaction_id}) "
                      "was not approved by both holders in time, so it was cancelled. No money moved.",
                 level=Notification.Level.WARNING)
            count += 1
    if count:
        logger.info("Cancelled %d payments left waiting for a co-holder", count)
    return count


def _validated(mandate: str, sole_limit) -> tuple[str, Decimal | None]:
    if mandate not in Mandate.values:
        raise JointAccountError(_("Choose who signs for payments."))
    if mandate != Mandate.LIMIT:
        return mandate, None
    if sole_limit is None or Decimal(sole_limit) <= 0:
        raise JointAccountError(_("Enter the most either of you may move alone."))
    return mandate, Decimal(sole_limit)


def _lock_joint(account: BankAccount, customer: User) -> BankAccount:
    account = BankAccount.objects.select_for_update().get(pk=account.pk)
    if not account.holdings.filter(customer=customer).exists():
        raise JointAccountError(_("This is not your account."))
    if not account.is_joint:
        raise JointAccountError(_("Only joint accounts have a signing mandate."))
    return account


def _apply(account: BankAccount, mandate: str, sole_limit) -> None:
    account.mandate, account.sole_limit = mandate, sole_limit
    account.proposed_mandate, account.proposed_sole_limit, account.mandate_proposed_by = "", None, None
    account.save(update_fields=["mandate", "sole_limit", "proposed_mandate", "proposed_sole_limit",
                                "mandate_proposed_by"])


def change_mandate(account: BankAccount, customer: User, *, mandate: str, sole_limit=None) -> bool:
    """A stricter mandate applies at once; a looser one waits for the other holder. True if it applied."""
    mandate, sole_limit = _validated(mandate, sole_limit)
    with transaction.atomic():
        account = _lock_joint(account, customer)
        if (mandate, sole_limit) == (account.mandate, account.sole_limit):
            raise JointAccountError(_("That is already how this account is signed for."))
        others = other_holders(account.pk, customer)
        described = BankAccount.describe_mandate(mandate, sole_limit)
        if is_stricter(mandate, sole_limit, account.mandate, account.sole_limit):
            _apply(account, mandate, sole_limit)
            tell(others, title="Signing mandate changed",
                  body=f"{_name(customer)} changed who signs for account {account.number}: {described}.")
            return True
        account.proposed_mandate, account.proposed_sole_limit = mandate, sole_limit
        account.mandate_proposed_by = customer
        account.save(update_fields=["proposed_mandate", "proposed_sole_limit", "mandate_proposed_by"])
        tell(others, title="Signing mandate change waiting for you",
              body=f"{_name(customer)} asked to change who signs for account {account.number} to: {described}. "
                   "Answer under Accounts.", level=Notification.Level.WARNING)
    return False


def answer_mandate_change(account: BankAccount, customer: User, *, accept: bool) -> BankAccount:
    """The other holder agrees to or declines a looser mandate; the holder who proposed it may withdraw it."""
    with transaction.atomic():
        account = _lock_joint(account, customer)
        if not account.proposed_mandate:
            raise JointAccountError(_("There is no change waiting for an answer."))
        proposer_id = account.mandate_proposed_by_id
        if proposer_id == customer.pk and accept:
            raise JointAccountError(_("The other holder must agree to this change."))
        described = account.proposed_mandate_display
        if accept:
            _apply(account, account.proposed_mandate, account.proposed_sole_limit)
            tell([proposer_id], title="Signing mandate changed",
                  body=f"{_name(customer)} agreed. Account {account.number} is now signed for by: {described}.",
                  level=Notification.Level.SUCCESS)
        else:
            _apply(account, account.mandate, account.sole_limit)
            withdrawn = proposer_id == customer.pk
            tell(other_holders(account.pk, customer) if withdrawn else [proposer_id],
                  title="Signing mandate change withdrawn" if withdrawn else "Signing mandate change declined",
                  body=f"{_name(customer)} {'withdrew' if withdrawn else 'declined'} the change to "
                       f"account {account.number}. It stays: {account.mandate_display}.")
    return account
