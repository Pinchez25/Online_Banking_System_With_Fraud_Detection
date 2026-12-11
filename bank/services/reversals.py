"""Undoing an approved transaction. Ledger rows are never edited or deleted: a mistake is
undone by posting a linked reversal, so both stay on the record."""
from __future__ import annotations

import logging
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext as _

from accounts.models import User
from accounts.policies import ensure_not_own
from bank.ledger import REVERSAL_TYPES, TransactionType
from bank.models import AccountHolder, Notification, ReversalRequest, Transaction
from bank.services.approval import lock_accounts
from bank.services.notifications import alert_holders
from institution.services import format_money

logger = logging.getLogger(__name__)

Status = ReversalRequest.Status
Response = ReversalRequest.Response


class ReversalError(ValueError):
    pass


def policy(key: str) -> int:
    return settings.REVERSALS[key]



def requests_involving(account_id) -> QuerySet[ReversalRequest]:
    return (ReversalRequest.objects
            .filter(Q(original__account_id=account_id) | Q(original__recipient_id=account_id))
            .select_related("original", "original__account", "original__recipient", "reversal")
            .prefetch_related("original__account__holders", "original__recipient__holders"))


def awaiting_answer_from(account_id) -> QuerySet[ReversalRequest]:
    """Requests the holders of `account_id` must answer because they received the money, soonest deadline first."""
    return (requests_involving(account_id)
            .filter(status=ReversalRequest.Status.AWAITING_RECIPIENT, original__recipient_id=account_id)
            .order_by("respond_by"))


def reversible_transfers(account_id) -> QuerySet[Transaction]:
    since = timezone.now() - timedelta(days=policy("CUSTOMER_WINDOW_DAYS"))
    return (Transaction.objects
            .filter(account_id=account_id, type=TransactionType.TRANSFER, status=Transaction.Status.APPROVED,
                    approved_at__gte=since, reverses__isnull=True, reversal__isnull=True)
            .exclude(reversal_requests__status__in=ReversalRequest.OPEN_STATUSES)
            .select_related("recipient")
            .prefetch_related("recipient__holders")
            .order_by("-approved_at"))



def _required(value: str, message: str, *, max_length: int = 500) -> str:
    value = (value or "").strip()
    if not value:
        raise ReversalError(message)
    if len(value) > max_length:
        raise ReversalError(_("Keep it to %(max)d characters.") % {"max": max_length})
    return value


def _check_reversible(original: Transaction) -> None:
    if original.status != Transaction.Status.APPROVED:
        raise ReversalError(_("Only approved transactions can be reversed."))
    if original.reverses_id:
        raise ReversalError(_("A reversal cannot itself be reversed."))
    if original.type not in REVERSAL_TYPES:
        raise ReversalError(
            _("A %(transaction_type)s is corrected from its loan, not reversed.")
            % {"transaction_type": original.get_type_display().lower()}
        )
    if Transaction.objects.filter(reverses=original).exists():
        raise ReversalError(_("This transaction has already been reversed."))
    if original.reversal_requests.filter(status__in=ReversalRequest.OPEN_STATUSES).exists():
        raise ReversalError(_("A reversal request for this transaction is already open."))


def _holder_id(original: Transaction):
    return {TransactionType.TRANSFER: original.recipient_id, TransactionType.DEPOSIT: original.account_id}.get(
        original.type)


def _local(when):
    return timezone.localtime(when) if timezone.is_aware(when) else when


def _deadline(when) -> str:
    return date_format(_local(when), "j M Y, H:i")


def _notify(account_id, title, body, level=Notification.Level.INFO):
    alert_holders(account_id, title=title, body=body, level=level)


def _holds(user, account_id) -> bool:
    return bool(account_id) and AccountHolder.objects.filter(account_id=account_id, customer_id=user.pk).exists()


def request_reversal(original: Transaction, *, requested_by, reason: str, details: str) -> ReversalRequest:
    details = _required(details, _("Explain what happened."))
    if reason not in ReversalRequest.Reason.values:
        raise ReversalError(_("Choose a reason for the reversal."))
    as_customer = _holds(requested_by, original.account_id)
    if as_customer:
        if reason == ReversalRequest.Reason.BANK_ERROR:
            raise ReversalError(_("Only the bank can record a bank error."))
    else:
        if not requested_by.can_approve_transactions():
            raise PermissionDenied(_("This user is not allowed to reverse transactions."))
        ensure_not_own(requested_by, accounts=(original.account_id, original.recipient_id), subject="transactions")

    now = timezone.now()
    with transaction.atomic():
        original = Transaction.objects.select_for_update().get(pk=original.pk)
        _check_reversible(original)
        holder_id = _holder_id(original)
        holder = lock_accounts(holder_id)[0] if holder_id else None
        if as_customer:
            User.objects.select_for_update().filter(pk=requested_by.pk).first()  # serialises the open-case count
            if not original.account.can_transact:
                raise ReversalError(_("Your account must be open and in good standing to ask for a reversal."))
            if original.type != TransactionType.TRANSFER:
                raise ReversalError(_("To query a deposit or withdrawal, contact the bank."))
            if (ReversalRequest.objects.filter(requested_by=requested_by, status__in=ReversalRequest.OPEN_STATUSES)
                    .count() >= policy("MAX_OPEN_PER_CUSTOMER")):
                raise ReversalError(
                    _("You already have %(count)d reversal requests open. Wait for one to be settled first.")
                    % {"count": policy("MAX_OPEN_PER_CUSTOMER")})
        window = policy("CUSTOMER_WINDOW_DAYS" if as_customer else "BANK_WINDOW_DAYS")
        approved_at = original.approved_at or original.date
        if now - approved_at > timedelta(days=window):
            raise ReversalError(
                _("A reversal must be requested within %(days)d days of the payment. This one was approved on "
                  "%(date)s.") % {"days": window, "date": date_format(_local(approved_at), "j M Y")})

        held = Decimal("0")
        if holder:
            held = max(min(original.amount, holder.available_balance), Decimal("0"))
            holder.held_balance += held
            holder.save(update_fields=["held_balance"])

        is_transfer = original.type == TransactionType.TRANSFER
        case = ReversalRequest.objects.create(
            original=original, reason=reason, details=details, requested_by=requested_by,
            held_account_id=holder_id, held_amount=held,
            status=Status.AWAITING_RECIPIENT if is_transfer else Status.UNDER_REVIEW,
            respond_by=now + timedelta(hours=policy("RESPONSE_HOURS")) if is_transfer else None,
            review_by=None if is_transfer else now + timedelta(days=policy("REVIEW_DAYS")),
        )
        amount, ref = format_money(original.amount), original.transaction_id
        if is_transfer:
            _notify(original.account_id, "Reversal requested",
                    f"We've asked the recipient of {amount} (ref {ref}) to return it. Case {case.reference}.")
            _notify(holder_id, "Please respond: payment reversal request",
                    f"The sender of {amount} (ref {ref}) says it was sent in error: {details}. "
                    f"{format_money(held)} is on hold until this is settled. Agree to return it or dispute it "
                    f"on the Reversals page by {_deadline(case.respond_by)}, or the bank will decide.",
                    Notification.Level.WARNING)
        else:
            _notify(original.account_id, f"{original.get_type_display()} under review",
                    f"The bank is reviewing {amount} (ref {ref}) for correction: {details}. "
                    + (f"{format_money(held)} is on hold until this is settled. " if held else "")
                    + f"Case {case.reference}.", Notification.Level.WARNING)
    logger.info("Reversal case %s opened for %s by %s (held %s)", case.reference, ref, requested_by.pk, held)
    return case


def _lock(case: ReversalRequest) -> ReversalRequest:
    return ReversalRequest.objects.select_for_update().select_related("original").get(pk=case.pk)


def _release_hold(case: ReversalRequest) -> None:
    if case.held_account_id and case.held_amount:
        [holder] = lock_accounts(case.held_account_id)
        holder.held_balance -= case.held_amount
        holder.save(update_fields=["held_balance"])


def _post_reversal(case: ReversalRequest, *, approved_by, now) -> Transaction:
    original = Transaction.objects.select_for_update().get(pk=case.original_id)
    if Transaction.objects.filter(reverses=original).exists():
        raise ReversalError(_("This transaction has already been reversed."))
    is_transfer = original.type == TransactionType.TRANSFER
    payer_id = _holder_id(original)
    payee_id = original.account_id if original.type in (TransactionType.TRANSFER, TransactionType.WITHDRAWAL) else None
    ids = [i for i in (payer_id, payee_id) if i]
    accounts = dict(zip(ids, lock_accounts(*ids), strict=True))

    amount = original.amount
    if payer_id:
        payer = accounts[payer_id]
        payer.held_balance -= case.held_amount
        amount = min(original.amount, payer.available_balance)
        if amount <= 0:
            raise ReversalError(_("Account %(number)s has nothing left to return.") % {"number": payer.number})
        payer.balance -= amount
    if payee_id:
        accounts[payee_id].balance += amount
    for account in accounts.values():
        account.save(update_fields=["balance", "held_balance"])

    reversal = Transaction.objects.create(
        account_id=payer_id if is_transfer else original.account_id,
        recipient_id=payee_id if is_transfer else None,
        type=REVERSAL_TYPES[original.type],
        amount=amount,
        status=Transaction.Status.APPROVED,
        approved_by=approved_by,
        approved_at=now,
        reverses=original,
        reversal_reason=f"{case.get_reason_display()}: {case.details}"[:255],
    )
    shortfall = original.amount - amount
    note = f" Only {format_money(amount)} could be recovered; {format_money(shortfall)} was already spent." \
        if shortfall else ""
    for account_id in accounts:
        _notify(account_id, f"{original.get_type_display()} reversed",
                f"{format_money(original.amount)} (ref {original.transaction_id}) was reversed by "
                f"{reversal.transaction_id}.{note}", Notification.Level.WARNING)
    return reversal


def _escalate(case: ReversalRequest, now, *, response, note="") -> None:
    case.status = Status.UNDER_REVIEW
    case.response, case.response_note = response, note
    case.responded_at = now if response != Response.NO_RESPONSE else None
    case.review_by = now + timedelta(days=policy("REVIEW_DAYS"))
    case.save(update_fields=["status", "response", "response_note", "responded_at", "review_by"])
    original = case.original
    why = "disputed it" if response == Response.DISPUTED else "did not respond in time"
    _notify(original.account_id, "Reversal passed to the bank",
            f"The recipient of {format_money(original.amount)} (ref {original.transaction_id}) {why}. "
            f"The bank will review case {case.reference} and decide by {_deadline(case.review_by)}.")
    _notify(original.recipient_id, "Reversal under bank review",
            f"Case {case.reference} for {format_money(original.amount)} is now with the bank. The money stays on "
            f"hold until it decides, by {_deadline(case.review_by)}.")


def respond(case: ReversalRequest, *, responder, agree: bool, note: str = "") -> ReversalRequest:
    if not agree:
        note = _required(note, _("Tell the bank why you are keeping the money."))
    too_late = False
    with transaction.atomic():
        case = _lock(case)
        if not _holds(responder, case.original.recipient_id):
            raise PermissionDenied(_("Only the person who received this payment can answer."))
        if case.status != Status.AWAITING_RECIPIENT:
            raise ReversalError(_("This request is no longer waiting for your answer."))
        now = timezone.now()
        if now > case.respond_by:
            _escalate(case, now, response=Response.NO_RESPONSE)
            too_late = True
        elif agree:
            case.reversal = _post_reversal(case, approved_by=None, now=now)
            case.status, case.response, case.responded_at, case.decided_at = (
                Status.REVERSED, Response.CONSENTED, now, now)
            case.save(update_fields=["reversal", "status", "response", "responded_at", "decided_at"])
        else:
            _escalate(case, now, response=Response.DISPUTED, note=note)
    if too_late:
        raise ReversalError(_("The time to answer has passed, so the bank is now reviewing this request."))
    logger.info("Reversal case %s answered by the recipient: %s", case.reference, case.response)
    return case


def cancel(case: ReversalRequest, *, cancelled_by) -> ReversalRequest:
    with transaction.atomic():
        case = _lock(case)
        if case.requested_by_id != cancelled_by.pk:
            raise PermissionDenied(_("Only the person who asked for this reversal can withdraw it."))
        if not case.is_open:
            raise ReversalError(_("This request is already closed."))
        _release_hold(case)
        case.status, case.decided_at = Status.CANCELLED, timezone.now()
        case.save(update_fields=["status", "decided_at"])
        _notify(case.held_account_id, "Reversal request withdrawn",
                f"Case {case.reference} for ref {case.original.transaction_id} was withdrawn. "
                f"{format_money(case.held_amount)} on hold has been released.", Notification.Level.SUCCESS)
    logger.info("Reversal case %s withdrawn by %s", case.reference, cancelled_by.pk)
    return case


def decide(case: ReversalRequest, *, decided_by, reverse: bool, note: str) -> ReversalRequest:
    note = _required(note, _("Record the reason for the decision."))
    if not decided_by.can_approve_transactions():
        raise PermissionDenied(_("This user is not allowed to decide reversals."))
    with transaction.atomic():
        case = _lock(case)
        ensure_not_own(decided_by, accounts=(case.original.account_id, case.original.recipient_id),
                       subject="transactions")
        ensure_not_own(decided_by, customers=(case.requested_by_id,), subject="reversal requests")
        if case.status != Status.UNDER_REVIEW:
            raise ReversalError(_("Only a request under review can be decided."))
        now = timezone.now()
        if reverse:
            case.reversal = _post_reversal(case, approved_by=decided_by, now=now)
            case.status = Status.REVERSED
        else:
            _release_hold(case)
            case.status = Status.DECLINED
            original = case.original
            for account_id in {original.account_id, original.recipient_id, case.held_account_id} - {None}:
                _notify(account_id, "Reversal declined",
                        f"The bank decided not to reverse {format_money(original.amount)} "
                        f"(ref {original.transaction_id}): {note}"
                        + (f" {format_money(case.held_amount)} on hold has been released."
                           if account_id == case.held_account_id and case.held_amount else ""))
        case.decided_by, case.decided_at, case.decision_note = decided_by, now, note
        case.save(update_fields=["reversal", "status", "decided_by", "decided_at", "decision_note"])
    logger.info("Reversal case %s decided by %s: %s", case.reference, decided_by.pk, case.status)
    return case


def escalate_unanswered(now=None) -> int:
    now = now or timezone.now()
    escalated = 0
    lapsed = ReversalRequest.objects.filter(status=Status.AWAITING_RECIPIENT, respond_by__lt=now)
    for pk in lapsed.values_list("pk", flat=True):
        with transaction.atomic():
            case = (ReversalRequest.objects.select_for_update(skip_locked=True).select_related("original")
                    .filter(pk=pk, status=Status.AWAITING_RECIPIENT).first())
            if case is None:
                continue
            _escalate(case, now, response=Response.NO_RESPONSE)
            escalated += 1
    if escalated:
        logger.info("Escalated %d unanswered reversal requests", escalated)
    return escalated
