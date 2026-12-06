"""Correcting an approved transaction. Ledger rows are never edited or deleted: a
mistake is undone by posting a linked reversal, so both stay on the record."""
from __future__ import annotations

import logging

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from accounts.policies import ensure_not_own
from bank.ledger import CREDIT, DEBIT, REVERSAL_TYPES, TransactionType, direction
from bank.models import Notification, Transaction
from bank.services.approval import lock_accounts
from bank.services.notifications import create_alert
from institution.services import format_money

logger = logging.getLogger(__name__)


class ReversalError(ValueError):
    pass


def reverse_transaction(original: Transaction, *, reversed_by, reason: str) -> Transaction:
    reason = (reason or "").strip()
    if not reason:
        raise ReversalError(_("Give a reason for the reversal."))
    if not reversed_by.can_approve_transactions():
        raise PermissionDenied(_("This user is not allowed to reverse transactions."))
    ensure_not_own(reversed_by, original.account_id, original.recipient_id, subject="transactions")

    with transaction.atomic():
        original = Transaction.objects.select_for_update().get(pk=original.pk)
        if original.status != Transaction.Status.APPROVED:
            raise ReversalError(_("Only approved transactions can be reversed."))
        if original.type not in REVERSAL_TYPES:
            raise ReversalError(
                _("A %(transaction_type)s is corrected from its loan, not reversed.")
                % {"transaction_type": original.get_type_display().lower()}
            )
        if original.reverses_id:
            raise ReversalError(_("A reversal cannot itself be reversed."))
        if Transaction.objects.filter(reverses=original).exists():
            raise ReversalError(_("This transaction has already been reversed."))

        reversal_type = REVERSAL_TYPES[original.type]
        is_transfer = original.type == TransactionType.TRANSFER
        owner_id, recipient_id = (original.recipient_id, original.account_id) if is_transfer else (original.account_id, None)
        moves = {owner_id: direction(reversal_type, is_recipient=False)} | ({recipient_id: CREDIT} if is_transfer else {})
        accounts = dict(zip(moves, lock_accounts(*moves), strict=True))

        for account_id, move in moves.items():
            if move == DEBIT and accounts[account_id].bank_balances < original.amount:
                raise ReversalError(
                    _("%(username)s has %(balance)s, not enough to take back %(amount)s.")
                    % {
                        "username": accounts[account_id].username,
                        "balance": format_money(accounts[account_id].bank_balances),
                        "amount": format_money(original.amount),
                    }
                )
        for account_id, move in moves.items():
            accounts[account_id].bank_balances += original.amount if move == CREDIT else -original.amount
            accounts[account_id].save(update_fields=["bank_balances"])

        reversal = Transaction.objects.create(
            account_id=owner_id,
            recipient_id=recipient_id,
            type=reversal_type,
            amount=original.amount,
            status=Transaction.Status.APPROVED,
            approved_by=reversed_by,
            approved_at=timezone.now(),
            reverses=original,
            reversal_reason=reason,
        )
        for account_id in accounts:
            create_alert(
                recipient_id=account_id, level=Notification.Level.WARNING,
                title=f"{original.get_type_display()} reversed",
                body=f"{format_money(original.amount)} (ref {original.transaction_id}) was reversed by "
                     f"{reversal.transaction_id}: {reason}",
            )
    logger.info("Transaction %s reversed by %s (%s)", original.transaction_id, reversal.transaction_id, reversed_by.pk)
    return reversal
