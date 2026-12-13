"""Customers closing their own accounts.

An account closes only when nothing is left in it or owed through it: no balance or money on hold, no loan,
no payment in flight and no reversal case open. A one-holder account then closes at once; a joint account
needs its other holder to agree, and the holder who asked can withdraw the request meanwhile. Closing
cancels the account's cards. The bank can still close or freeze any account from the admin.
"""
from __future__ import annotations

import logging

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext as _

from accounts.models import User
from bank.ledger import involving
from bank.models import BankAccount, Card, Notification, ReversalRequest, Transaction
from bank.services.joint_accounts import other_holders, tell
from loans.models import Loan

logger = logging.getLogger(__name__)


class AccountClosureError(Exception):
    """Something the holder can understand and act on."""


def _lock_held(account: BankAccount, customer: User) -> BankAccount:
    account = BankAccount.objects.select_for_update().get(pk=account.pk)
    if not account.holdings.filter(customer=customer).exists():
        raise AccountClosureError(_("This is not your account."))
    if account.status != BankAccount.Status.ACTIVE:
        raise AccountClosureError(_("Only an open account can be closed. Contact support about this one."))
    return account


def blockers(account: BankAccount) -> list[str]:
    """Why `account` cannot close yet; empty when it can."""
    reasons = []
    if account.balance or account.held_balance:
        reasons.append(_("Move the money out first: the balance must be zero."))
    if Loan.objects.filter(account_id=account.pk, status__in=Loan.OPEN_STATUSES).exists():
        reasons.append(_("Repay or withdraw the loan on this account first."))
    if Transaction.objects.filter(involving(account.pk), status__in=Transaction.OPEN_STATUSES).exists():
        reasons.append(_("Wait for the payments in progress to finish."))
    if ReversalRequest.objects.filter(
            Q(held_account_id=account.pk) | Q(original__account_id=account.pk) | Q(original__recipient_id=account.pk),
            status__in=ReversalRequest.OPEN_STATUSES).exists():
        reasons.append(_("Wait for the open reversal case to be settled."))
    return reasons


def _ensure_closable(account: BankAccount) -> None:
    if reasons := blockers(account):
        raise AccountClosureError(" ".join(reasons))


def _close(account: BankAccount) -> None:
    account.status = BankAccount.Status.CLOSED
    account.closure_requested_by, account.closure_requested_at = None, None
    account.proposed_mandate, account.proposed_sole_limit, account.mandate_proposed_by = "", None, None
    account.save(update_fields=["status", "closure_requested_by", "closure_requested_at", "proposed_mandate",
                                "proposed_sole_limit", "mandate_proposed_by"])
    account.cards.filter(status__in=Card.LIVE_STATUSES).update(status=Card.Status.CANCELLED)
    logger.info("Account %s closed by its holders", account.pk)


def request_closure(account: BankAccount, customer: User) -> bool:
    """Close `account` now, or, on a joint account, ask the other holder. True if it closed."""
    with transaction.atomic():
        account = _lock_held(account, customer)
        _ensure_closable(account)
        others = other_holders(account.pk, customer)
        name = customer.get_full_name() or customer.username
        if not others:
            _close(account)
            return True
        if account.closure_requested_by_id:
            raise AccountClosureError(_("Closing this account is already waiting for an answer."))
        account.closure_requested_by, account.closure_requested_at = customer, timezone.now()
        account.save(update_fields=["closure_requested_by", "closure_requested_at"])
        tell(others, title="Account closure waiting for you",
             body=f"{name} asked to close joint account {account.number}. Answer under Accounts.",
             level=Notification.Level.WARNING)
    return False


def answer_closure(account: BankAccount, customer: User, *, accept: bool) -> BankAccount:
    """The other holder agrees (the account closes) or declines; the holder who asked may withdraw."""
    with transaction.atomic():
        account = _lock_held(account, customer)
        asked_by = account.closure_requested_by_id
        if not asked_by:
            raise AccountClosureError(_("Nobody has asked to close this account."))
        if accept and asked_by == customer.pk:
            raise AccountClosureError(_("The other holder must agree to close the account."))
        name = customer.get_full_name() or customer.username
        if accept:
            _ensure_closable(account)
            _close(account)
            tell([asked_by], title="Account closed",
                 body=f"{name} agreed, and joint account {account.number} is now closed.",
                 level=Notification.Level.SUCCESS)
            return account
        account.closure_requested_by, account.closure_requested_at = None, None
        account.save(update_fields=["closure_requested_by", "closure_requested_at"])
        withdrawn = asked_by == customer.pk
        tell(other_holders(account.pk, customer) if withdrawn else [asked_by],
             title="Account closure withdrawn" if withdrawn else "Account closure declined",
             body=f"{name} {'withdrew the request' if withdrawn else 'did not agree'} to close joint account "
                  f"{account.number}. It stays open.")
    return account
