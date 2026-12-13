"""Customer-initiated money movements. Every request — deposit, withdrawal or
transfer — follows one path: validate, persist in SCREENING, and emit a
TransactionRequested event through the outbox. Money only moves later, on
approval (bank.services.approval). A payment a joint account's mandate needs
both holders for waits for the other holder first (bank.services.joint_accounts)."""
from __future__ import annotations

import logging
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from bank.ledger import OUTGOING_TYPES, TransactionType
from bank.models import BankAccount, Notification, Transaction
from bank.services.idempotency import RequestKeyReused, earlier_request
from bank.services.notifications import create_alert
from bank.services.utils import insufficient_funds_message
from events import outbox, topics
from events.contracts import TransactionRequested
from institution.services import format_money

logger = logging.getLogger(__name__)

DEPOSIT, WITHDRAWAL, TRANSFER = TransactionType.DEPOSIT, TransactionType.WITHDRAWAL, TransactionType.TRANSFER


def limits_table() -> list[tuple]:
    """(label, *limits) for each kind of customer request, as configured in TRANSACTION_LIMITS."""
    return [(label, *settings.TRANSACTION_LIMITS[code])
            for code, label in ((DEPOSIT, "Deposit"), (WITHDRAWAL, "Withdrawal"), (TRANSFER, "Transfer"))]


class TransactionRequestError(Exception):
    """A request the customer can fix; `field` names the form field at fault."""

    def __init__(self, message: str, field: str | None = "amount"):
        super().__init__(message)
        self.message, self.field = message, field


class AccountBlockedError(TransactionRequestError):
    def __init__(self):
        super().__init__(
            _("Your account is restricted while we review recent activity, so withdrawals and transfers "
              "are paused. Contact support if you need help."),
            field=None,
        )


class AccountNotOpenError(TransactionRequestError):
    def __init__(self):
        super().__init__(
            _("This account is not open, so it cannot be used for payments."),
            field=None,
        )


def validate_amount(txn_type: str, amount) -> Decimal:
    try:
        amount = Decimal(str(amount))
    except InvalidOperation:
        raise TransactionRequestError(_("Enter a valid amount.")) from None
    minimum, maximum = settings.TRANSACTION_LIMITS[txn_type]
    if not amount.is_finite() or amount < minimum:
        raise TransactionRequestError(
            _("The minimum amount is %(amount)s.") % {"amount": format_money(minimum, places=0)}
        )
    if amount > maximum:
        raise TransactionRequestError(
            _("The maximum amount is %(amount)s.") % {"amount": format_money(maximum, places=0)}
        )
    return amount


def ensure_can_receive(account: BankAccount, recipient: BankAccount | None) -> None:
    if recipient is None:
        raise TransactionRequestError(_("Choose a recipient."), field="recipient")
    if recipient.pk == account.pk:
        raise TransactionRequestError(_("You cannot transfer money to the account it comes from."), field="recipient")
    if recipient.status != BankAccount.Status.ACTIVE or recipient.has_blocked_holder():
        raise TransactionRequestError(_("This account cannot receive payments."), field="recipient")


def ensure_can_pay(sender: BankAccount, txn_type: str, amount: Decimal) -> None:
    """`sender` is locked; the money may leave it (or arrive, for a deposit) now."""
    if txn_type in OUTGOING_TYPES and sender.has_blocked_holder():
        raise AccountBlockedError()
    if sender.status != BankAccount.Status.ACTIVE:
        raise AccountNotOpenError()
    if txn_type != DEPOSIT and amount > sender.available_balance:
        raise TransactionRequestError(insufficient_funds_message(sender))


def submit_for_screening(txn: Transaction, *, sender: BankAccount, recipient: BankAccount | None) -> None:
    """Emit the event the fraud scorer reads. `txn` is in SCREENING and `sender` is locked."""
    occurred = timezone.now()
    event = TransactionRequested(
        transaction_id=str(txn.pk),
        reference=txn.transaction_id,
        type=txn.type,
        amount=float(txn.amount),
        account_id=str(sender.pk),
        sender_balance=float(sender.balance),
        occurred_at=timezone.localtime(occurred).isoformat() if settings.USE_TZ else occurred.isoformat(),
        recipient_id=str(recipient.pk) if recipient else None,
        recipient_balance=float(recipient.balance) if recipient else None,
    )
    outbox.enqueue(topics.TRANSACTION_REQUESTED, key=sender.pk, payload=event.to_payload())


def _ask_other_holders(txn: Transaction, requested_by) -> None:
    name = requested_by.get_full_name() or requested_by.username
    for holder_id in txn.account.holdings.exclude(customer_id=requested_by.pk).values_list("customer_id", flat=True):
        create_alert(
            recipient_id=holder_id,
            title="Payment waiting for your approval",
            body=f"{name} asked to make a {txn.get_type_display().lower()} of {format_money(txn.amount)} from "
                 f"account {txn.account.number}, which needs you both. Answer under Accounts.",
            level=Notification.Level.WARNING,
        )


def request_transaction(*, account: BankAccount, txn_type: str, amount, recipient: BankAccount | None = None,
                        request_key=None, requested_by=None) -> Transaction:
    """`account` is the bank account the money comes from (or goes into, for a deposit); the caller
    has already checked that `requested_by` holds it. When the account's mandate needs both holders,
    the payment waits for the other one."""
    amount = validate_amount(txn_type, amount)
    if txn_type == TRANSFER:
        ensure_can_receive(account, recipient)
    else:
        recipient = None

    with transaction.atomic():
        sender = (
            BankAccount.objects.select_for_update()
            .only("id", "number", "status", "balance", "held_balance", "mandate", "sole_limit")
            .get(pk=account.pk)
        )
        try:
            earlier = earlier_request(sender.pk, request_key, txn_type=txn_type, amount=amount,
                                      recipient_id=recipient.pk if recipient else None)
        except RequestKeyReused as error:
            raise TransactionRequestError(str(error), field=None) from None
        if earlier:
            logger.info("Repeated request %s returns transaction %s", request_key, earlier.transaction_id)
            return earlier
        ensure_can_pay(sender, txn_type, amount)
        co_signed = txn_type != DEPOSIT and sender.needs_both_holders(amount)
        if co_signed and requested_by is None:
            raise TransactionRequestError(_("Both holders must sign this payment."), field=None)

        txn = Transaction.objects.create(
            account=sender,
            recipient_id=recipient.pk if recipient else None,
            type=txn_type,
            amount=amount,
            status=Transaction.Status.AWAITING_CO_HOLDER if co_signed else Transaction.Status.SCREENING,
            requested_by=requested_by,
            request_key=request_key,
        )
        if co_signed:
            _ask_other_holders(txn, requested_by)
        else:
            submit_for_screening(txn, sender=sender, recipient=recipient)

    logger.info("Transaction %s (%s) from account %s is %s", txn.transaction_id, txn_type, sender.pk, txn.status)
    return txn
