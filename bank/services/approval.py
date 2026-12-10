from __future__ import annotations

import logging
from dataclasses import dataclass, field
from decimal import Decimal

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from accounts.models import Account
from accounts.policies import ensure_not_own
from bank.ledger import REQUESTABLE_TYPES, TransactionType
from bank.models import Transaction

logger = logging.getLogger(__name__)


class TransactionOnHoldError(ValueError):
    """Stays pending: approvable once the block is lifted, or rejected if the fraud is confirmed."""

    def __init__(self):
        super().__init__(_("On hold: an account in this payment is blocked pending a fraud review."))


@dataclass(frozen=True, slots=True)
class BatchApprovalResult:
    approved_count: int
    errors: list[tuple[str, str]] = field(default_factory=list)  # (reference, reason)

    @property
    def error_count(self) -> int:
        return len(self.errors)


def _validate_transaction_amount(amount):
    """Validate the transaction amount before modifying any database state."""
    if amount is None:
        raise ValueError(_("Transaction amount is required."))

    if not isinstance(amount, Decimal):
        amount = Decimal(str(amount))

    if not amount.is_finite():
        raise ValueError(_("Transaction amount must be finite."))

    if amount <= Decimal("0"):
        raise ValueError(_("Transaction amount must be greater than zero."))


def lock_accounts(*account_ids) -> list[Account]:
    """Lock accounts in primary-key order, so payments between the same accounts in
    opposite directions cannot deadlock. Returns them in the order given."""
    locked = {a.pk: a for a in Account.objects.select_for_update().filter(pk__in=account_ids).order_by("pk")}
    try:
        return [locked[account_id] for account_id in account_ids]
    except KeyError:
        raise ValueError(_("The account associated with this transaction no longer exists.")) from None


def _reject_transaction(transaction_instance, message):
    """Persist a transaction as REJECTED and return the error to raise once committed."""
    transaction_instance.status = Transaction.Status.REJECTED
    transaction_instance.save(update_fields=["status"])
    return ValueError(message)


def _assert_not_self_approval(transaction_instance, approved_by):
    ensure_not_own(approved_by, transaction_instance.account_id, transaction_instance.recipient_id,
                   subject="transactions")


def approve_transaction(transaction_instance, approved_by=None):
    """Approve a pending transaction and apply its balance changes.

    The transaction row is locked first to prevent concurrent approval of the
    same transaction.

    Accounts are locked through lock_accounts, in primary-key order.

    Insufficient-funds transactions are persisted as REJECTED before the
    corresponding ValueError is raised. Payments held by a blocked account
    raise TransactionOnHoldError and stay PENDING.
    """
    rejection_error = None

    with transaction.atomic():
        try:
            transaction_instance = (
                Transaction.objects
                .select_for_update()
                .get(pk=transaction_instance.pk)
            )
        except Transaction.DoesNotExist:
            raise ValueError(_("The transaction no longer exists.")) from None

        if transaction_instance.status != Transaction.Status.PENDING:
            raise ValueError(_("Only pending transactions can be approved."))

        if approved_by is not None and not approved_by.can_approve_transactions():
            raise PermissionDenied(
                _("This user is not allowed to approve transactions.")
            )

        _assert_not_self_approval(transaction_instance, approved_by)

        if transaction_instance.type not in REQUESTABLE_TYPES:
            raise ValueError(
                _("Unsupported transaction type: %(transaction_type)s") % {
                    "transaction_type": transaction_instance.type,
                }
            )

        _validate_transaction_amount(transaction_instance.amount)

        if transaction_instance.type == TransactionType.TRANSFER:
            if transaction_instance.recipient_id == transaction_instance.account_id:
                raise ValueError(_("An account cannot transfer funds to itself."))
            account, recipient = lock_accounts(transaction_instance.account_id, transaction_instance.recipient_id)
            transaction_instance.account, transaction_instance.recipient = account, recipient
        else:
            [account] = lock_accounts(transaction_instance.account_id)
            transaction_instance.account = account

        if transaction_instance.held_by_block:
            raise TransactionOnHoldError()

        if transaction_instance.type == TransactionType.TRANSFER:
            if account.available_balance < transaction_instance.amount:
                rejection_error = _reject_transaction(
                    transaction_instance,
                    _("The account does not have enough funds to complete this transfer."),
                )
            else:
                account.bank_balances -= transaction_instance.amount
                recipient.bank_balances += transaction_instance.amount

                account.save(update_fields=["bank_balances"])
                recipient.save(update_fields=["bank_balances"])

        elif (
                transaction_instance.type == TransactionType.WITHDRAWAL
                and account.available_balance < transaction_instance.amount
        ):
            rejection_error = _reject_transaction(
                transaction_instance,
                _("The account does not have enough funds to complete this withdrawal."),
            )

        elif transaction_instance.type == TransactionType.DEPOSIT:
            account.bank_balances += transaction_instance.amount
            account.save(update_fields=["bank_balances"])

        elif transaction_instance.type == TransactionType.WITHDRAWAL:
            account.bank_balances -= transaction_instance.amount
            account.save(update_fields=["bank_balances"])

        if rejection_error is None:
            transaction_instance.status = Transaction.Status.APPROVED
            transaction_instance.approved_by = approved_by
            transaction_instance.approved_at = timezone.now()
            transaction_instance.save(
                update_fields=[
                    "status",
                    "approved_by",
                    "approved_at",
                ]
            )

    if rejection_error is not None:
        raise rejection_error

    return transaction_instance


def approve_batch(queryset, approved_by=None) -> BatchApprovalResult:
    """Approve a batch of pending transactions.

    Transactions are filtered to only pending ones, with accounts and recipients
    prefetched to minimize database queries.
    """
    if approved_by is not None and not approved_by.can_approve_transactions():
        raise PermissionDenied(_("This user is not allowed to approve transactions."))

    pending_txns = queryset.filter(status=Transaction.Status.PENDING).select_related(
        "account", "recipient"
    )
    approved_count, errors = 0, []

    for txn in pending_txns:
        try:
            approve_transaction(txn, approved_by=approved_by)
            approved_count += 1
        except (ValueError, PermissionDenied) as exc:
            logger.warning("Failed to approve transaction %s: %s", txn.pk, exc)
            errors.append((txn.transaction_id, str(exc)))

    return BatchApprovalResult(approved_count=approved_count, errors=errors)


def reject_batch(queryset, approved_by=None) -> int:
    """Reject a batch of pending transactions."""
    if approved_by is not None and not approved_by.can_approve_transactions():
        raise PermissionDenied(_("This user is not allowed to reject transactions."))

    pending_txns = queryset.filter(status=Transaction.Status.PENDING)
    return pending_txns.update(
        status=Transaction.Status.REJECTED,
        approved_by=approved_by,
        approved_at=timezone.now(),
    )
