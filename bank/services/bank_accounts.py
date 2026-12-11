"""Which bank accounts a customer holds, and which one their pages are working on."""
from __future__ import annotations

import uuid

from django.db.models import QuerySet
from django.http import Http404

from bank.models import BankAccount

SESSION_KEY = "current_account"


def accounts_of(user) -> QuerySet[BankAccount]:
    return BankAccount.objects.held_by(user).exclude(status=BankAccount.Status.CLOSED).order_by("opened_at")


def held_account(user, account_id) -> BankAccount:
    """One of `user`'s accounts, or 404."""
    try:
        account_id = uuid.UUID(str(account_id))
    except ValueError:
        raise Http404("No such account.") from None
    account = accounts_of(user).filter(pk=account_id).first()
    if account is None:
        raise Http404("No such account.")
    return account


def request_accounts(request) -> list[BankAccount]:
    """The signed-in customer's accounts, loaded once per request."""
    if not hasattr(request, "_bank_accounts"):
        request._bank_accounts = list(accounts_of(request.user)) if request.user.is_authenticated else []
    return request._bank_accounts


def current_account(request) -> BankAccount | None:
    """The account chosen in this session, else the customer's oldest one."""
    accounts = request_accounts(request)
    chosen = request.session.get(SESSION_KEY)
    return next((a for a in accounts if str(a.pk) == chosen), accounts[0] if accounts else None)


def select_account(request, account_id) -> BankAccount:
    account = held_account(request.user, account_id)
    request.session[SESSION_KEY] = str(account.pk)
    return account
