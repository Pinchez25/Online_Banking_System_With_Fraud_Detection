"""Customer-initiated money movements. Every request — deposit, withdrawal or
transfer — follows one path: validate, persist in SCREENING, and emit a
TransactionRequested event through the outbox. Money only moves later, on
approval (bank.services.approval)."""
from __future__ import annotations

import logging
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from accounts.models import Account
from bank.ledger import OUTGOING_TYPES, TransactionType
from bank.models import Transaction
from bank.services.beneficiaries import mark_used
from bank.services.cards import has_usable_card
from bank.services.idempotency import RequestKeyReused, earlier_request
from bank.services.utils import insufficient_funds_message
from events import outbox, topics
from events.contracts import TransactionRequested
from institution.services import format_money

logger = logging.getLogger(__name__)

DEPOSIT, WITHDRAWAL, TRANSFER = TransactionType.DEPOSIT, TransactionType.WITHDRAWAL, TransactionType.TRANSFER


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
            _("Your account is not open yet. You can transact once your application is approved."),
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


def request_transaction(*, account, txn_type: str, amount, recipient: Account | None = None,
                        request_key=None) -> Transaction:
    amount = validate_amount(txn_type, amount)
    if txn_type == TRANSFER:
        if recipient is None:
            raise TransactionRequestError(_("Choose a recipient."), field="recipient")
        if recipient.pk == account.pk:
            raise TransactionRequestError(_("You cannot transfer money to your own account."), field="recipient")
        if recipient.status != Account.Status.ACTIVE or recipient.is_blocked:
            raise TransactionRequestError(_("This account cannot receive payments."), field="recipient")
    else:
        recipient = None

    with transaction.atomic():
        # Lock only the sender: no balances change here, but this serialises a
        # customer's concurrent requests against the same balance snapshot.
        sender = (
            Account.objects.select_for_update()
            .only("id", "status", "bank_balances", "held_balance", "is_blocked")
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
        if sender.is_blocked and txn_type in OUTGOING_TYPES:
            raise AccountBlockedError()
        if sender.status != Account.Status.ACTIVE:
            raise AccountNotOpenError()
        if txn_type == WITHDRAWAL and not has_usable_card(sender.pk):
            raise TransactionRequestError(
                _("Withdrawals need an active debit card. Unfreeze your card and try again."),
                field=None,
            )
        if txn_type != DEPOSIT and amount > sender.available_balance:
            raise TransactionRequestError(insufficient_funds_message(sender))

        txn = Transaction.objects.create(
            account_id=sender.pk,
            recipient_id=recipient.pk if recipient else None,
            type=txn_type,
            amount=amount,
            status=Transaction.Status.SCREENING,
            request_key=request_key,
        )
        event = TransactionRequested(
            transaction_id=str(txn.pk),
            reference=txn.transaction_id,
            type=txn_type,
            amount=float(amount),
            account_id=str(sender.pk),
            sender_balance=float(sender.bank_balances),
            occurred_at=timezone.localtime(txn.date).isoformat() if settings.USE_TZ else txn.date.isoformat(),
            recipient_id=str(recipient.pk) if recipient else None,
            recipient_balance=float(recipient.bank_balances) if recipient else None,
        )
        # Keyed by sender so one customer's events stay ordered on one partition.
        outbox.enqueue(topics.TRANSACTION_REQUESTED, key=sender.pk, payload=event.to_payload())
        if recipient:
            mark_used(owner_id=sender.pk, recipient_id=recipient.pk)

    logger.info("Transaction %s (%s) submitted for screening by account %s", txn.transaction_id, txn_type, sender.pk)
    return txn
