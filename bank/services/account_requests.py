"""Verified customers asking for more accounts. A personal account opens at once. A joint account
needs the co-holder to agree and then a staff decision, because it gives another person access to
the money."""
from __future__ import annotations

import logging

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from accounts.models import KYC, User
from accounts.policies import ensure_not_own
from bank.models import AccountHolder, AccountRequest, BankAccount, Notification
from bank.products import Mandate
from bank.services.notifications import create_alert
from bank.services.onboarding import open_bank_account

logger = logging.getLogger(__name__)


class AccountRequestError(Exception):
    pass


def _ensure_may_hold_another(customer: User) -> None:
    if not customer.is_verified:
        raise AccountRequestError(_("Verify your identity before opening another account."))
    if customer.is_blocked:
        raise AccountRequestError(_("New accounts can't be opened while your accounts are restricted."))
    held = BankAccount.objects.held_by(customer).exclude(status=BankAccount.Status.CLOSED).count()
    if held >= settings.BANK_ACCOUNTS["MAX_PER_CUSTOMER"]:
        raise AccountRequestError(_("You already hold the most accounts we allow (%(limit)d).") % {
            "limit": settings.BANK_ACCOUNTS["MAX_PER_CUSTOMER"]})


def _verified_customer(email: str) -> User | None:
    return User.objects.filter(email__iexact=email.strip(), is_staff=False, is_active=True,
                               kyc__status=KYC.Status.APPROVED).first()


def request_account(customer: User, account_type: str, *, co_holder_email: str = "", mandate: str = Mandate.EITHER,
                    sole_limit=None) -> AccountRequest:
    """Open a personal account now, or invite `co_holder_email` to share a joint one signed for under
    `mandate`, which the co-holder agrees to by accepting."""
    if account_type not in BankAccount.Type.values:
        raise AccountRequestError(_("Choose a savings or current account."))
    with transaction.atomic():
        customer = User.objects.select_for_update().get(pk=customer.pk)
        _ensure_may_hold_another(customer)
        if not co_holder_email:
            account = open_bank_account(customer, account_type)
            request = AccountRequest.objects.create(requested_by=customer, type=account_type,
                                                    status=AccountRequest.Status.OPENED, account=account)
            create_alert(recipient_id=customer.pk, title="New account opened",
                         body=f"{account.get_type_display()} account {account.number} is ready to use.",
                         level=Notification.Level.SUCCESS)
            logger.info("Customer %s opened account %s", customer.pk, account.pk)
            return request
        co_holder = _verified_customer(co_holder_email)
        if co_holder is None or co_holder.pk == customer.pk:
            raise AccountRequestError(_("We couldn't find another verified customer with that email."))
        if AccountRequest.objects.filter(requested_by=customer, co_holder=co_holder,
                                         status__in=AccountRequest.OPEN_STATUSES).exists():
            raise AccountRequestError(_("You already have a joint account request with this customer."))
        if mandate not in Mandate.values or (mandate == Mandate.LIMIT and not (sole_limit and sole_limit > 0)):
            raise AccountRequestError(_("Choose who signs for payments, and the limit if there is one."))
        request = AccountRequest.objects.create(requested_by=customer, type=account_type, co_holder=co_holder,
                                                status=AccountRequest.Status.AWAITING_CO_HOLDER, mandate=mandate,
                                                sole_limit=sole_limit if mandate == Mandate.LIMIT else None)
        create_alert(recipient_id=co_holder.pk, title="Joint account invitation",
                     body=f"{customer.get_full_name()} invited you to share a {request.get_type_display().lower()} "
                          f"account, signed for by: {request.mandate_display}. Answer under Accounts.")
    return request


def _with_people():
    return AccountRequest.objects.select_related("requested_by", "co_holder", "account")


def invitations_for(customer: User):
    """Joint-account invitations waiting for `customer` to answer."""
    return _with_people().filter(co_holder=customer, status=AccountRequest.Status.AWAITING_CO_HOLDER)


def joint_requests_by(customer: User, *, limit: int = 10):
    """The joint accounts `customer` has asked for, most recent first."""
    return _with_people().filter(requested_by=customer).exclude(co_holder=None)[:limit]


def _lock(request: AccountRequest, status: str) -> AccountRequest:
    request = (AccountRequest.objects.select_for_update(of=("self",)).select_related("requested_by", "co_holder")
               .get(pk=request.pk))
    if request.status != status:
        raise AccountRequestError(_("This request has already moved on."))
    return request


def respond_to_invitation(request: AccountRequest, co_holder: User, *, accept: bool) -> AccountRequest:
    """The invited co-holder agrees (sending the request to the bank) or declines."""
    with transaction.atomic():
        request = _lock(request, AccountRequest.Status.AWAITING_CO_HOLDER)
        if request.co_holder_id != co_holder.pk:
            raise AccountRequestError(_("This invitation is not addressed to you."))
        if accept:
            _ensure_may_hold_another(request.co_holder)
        request.status = AccountRequest.Status.UNDER_REVIEW if accept else AccountRequest.Status.DECLINED
        request.responded_at = timezone.now()
        request.save(update_fields=["status", "responded_at"])
        name = request.co_holder.get_full_name()
        create_alert(
            recipient_id=request.requested_by_id,
            title="Joint account invitation accepted" if accept else "Joint account invitation declined",
            body=f"{name} agreed to the joint account. The bank will review it, usually within one working day."
            if accept else f"{name} declined the joint account.",
            level=Notification.Level.INFO if accept else Notification.Level.WARNING,
        )
    return request


def cancel_request(request: AccountRequest, customer: User) -> AccountRequest:
    with transaction.atomic():
        request = AccountRequest.objects.select_for_update().get(pk=request.pk)
        if request.requested_by_id != customer.pk:
            raise AccountRequestError(_("Only the customer who asked can cancel this request."))
        if not request.is_open:
            raise AccountRequestError(_("This request has already moved on."))
        request.status = AccountRequest.Status.CANCELLED
        request.save(update_fields=["status"])
        create_alert(recipient_id=request.co_holder_id, title="Joint account request cancelled",
                     body="The customer who invited you cancelled the joint account request.")
    return request


def _both(request: AccountRequest, *, title: str, body: str, level=Notification.Level.INFO) -> None:
    for customer_id in (request.requested_by_id, request.co_holder_id):
        create_alert(recipient_id=customer_id, title=title, body=body, level=level)


def approve_account_request(request: AccountRequest, *, reviewer=None) -> BankAccount:
    """Open the joint account, with the requester as primary holder."""
    ensure_not_own(reviewer, customers=(request.requested_by_id, request.co_holder_id), subject="account request")
    with transaction.atomic():
        request = _lock(request, AccountRequest.Status.UNDER_REVIEW)
        for customer in User.objects.select_for_update().filter(
                pk__in=(request.requested_by_id, request.co_holder_id)).order_by("pk"):
            _ensure_may_hold_another(customer)
        account = open_bank_account(request.requested_by, request.type)
        account.mandate, account.sole_limit = request.mandate, request.sole_limit
        account.save(update_fields=["mandate", "sole_limit"])
        AccountHolder.objects.create(account=account, customer=request.co_holder, role=AccountHolder.Role.JOINT)
        request.status, request.account = AccountRequest.Status.OPENED, account
        request.decided_by, request.decided_at = reviewer, timezone.now()
        request.save(update_fields=["status", "account", "decided_by", "decided_at"])
        _both(request, title="Joint account opened",
              body=f"Joint {account.get_type_display().lower()} account {account.number} is ready to use.",
              level=Notification.Level.SUCCESS)
    logger.info("Joint account %s opened from request %s", account.pk, request.pk)
    return account


def reject_account_request(request: AccountRequest, *, reviewer=None, note: str) -> AccountRequest:
    note = (note or "").strip()
    if not note:
        raise AccountRequestError(_("Tell the customers why."))
    ensure_not_own(reviewer, customers=(request.requested_by_id, request.co_holder_id), subject="account request")
    with transaction.atomic():
        request = _lock(request, AccountRequest.Status.UNDER_REVIEW)
        request.status, request.decision_note = AccountRequest.Status.REJECTED, note
        request.decided_by, request.decided_at = reviewer, timezone.now()
        request.save(update_fields=["status", "decision_note", "decided_by", "decided_at"])
        _both(request, title="Joint account not approved", body=note, level=Notification.Level.DANGER)
    return request
