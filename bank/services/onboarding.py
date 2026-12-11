"""Customer applications and bank accounts: staff approve or reject a sign-up, and approval
opens the customer's first account with a debit card."""
from __future__ import annotations

import logging
import secrets

from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from accounts.models import User
from accounts.policies import ensure_not_own
from accounts.validators import luhn_checksum_ok
from bank.models import AccountHolder, BankAccount, Card, Notification
from bank.services import card_vault
from bank.services.notifications import create_alert

logger = logging.getLogger(__name__)

ACCOUNT_NUMBER_PREFIX = "01"
ACCOUNT_NUMBER_LENGTH = 12
CARD_BIN = "424242"
CARD_LENGTH = 16
CARD_VALID_YEARS = 4


class ApplicationError(Exception):
    pass


def _random_digits(count: int) -> str:
    return "".join(secrets.choice("0123456789") for _ in range(count))


def _unused(model, field: str, generate) -> str:
    while model.objects.filter(**{field: (value := generate())}).exists():
        pass
    return value


def generate_account_number() -> str:
    return _unused(BankAccount, "number",
                   lambda: ACCOUNT_NUMBER_PREFIX + _random_digits(ACCOUNT_NUMBER_LENGTH - len(ACCOUNT_NUMBER_PREFIX)))


def _card_number() -> str:
    body = CARD_BIN + _random_digits(CARD_LENGTH - len(CARD_BIN) - 1)
    return next(body + digit for digit in "0123456789" if luhn_checksum_ok(body + digit))


def open_bank_account(customer: User, account_type: str = BankAccount.Type.SAVINGS, *,
                      role: str = AccountHolder.Role.PRIMARY) -> BankAccount:
    account = BankAccount.objects.create(number=generate_account_number(), type=account_type)
    AccountHolder.objects.create(account=account, customer=customer, role=role)
    return account


def issue_card(account: BankAccount, holder: User) -> Card:
    today = timezone.now().date()
    while Card.objects.filter(number_digest=card_vault.digest(number := _card_number())).exists():
        pass
    card = Card(account=account, holder=holder, expiry_month=today.month, expiry_year=today.year + CARD_VALID_YEARS)
    card.set_number(number)
    card.save()
    return card


def _lock_pending(customer_id) -> User:
    customer = User.objects.select_for_update().get(pk=customer_id)
    if customer.status != User.Status.PENDING:
        raise ApplicationError(
            _("%(username)s's application has already been decided.") % {"username": customer.username}
        )
    return customer


def approve_application(customer: User, *, reviewer=None) -> BankAccount:
    """Approve a sign-up and open the customer's first account, with a debit card."""
    ensure_not_own(reviewer, customers=(customer.pk,), subject="account application")
    with transaction.atomic():
        customer = _lock_pending(customer.pk)
        customer.status = User.Status.ACTIVE
        customer.save(update_fields=["status"])
        account = open_bank_account(customer)
        card = issue_card(account, customer)
        create_alert(
            recipient_id=customer.pk,
            title="Your account is open",
            body=f"Account number {account.number} is ready, and your debit card ending "
                 f"{card.last4} is active.",
            level=Notification.Level.SUCCESS,
        )
    logger.info("Approved customer %s and opened account %s", customer.pk, account.pk)
    return account


def reject_application(customer: User, reason: str = "", *, reviewer=None) -> User:
    with transaction.atomic():
        customer = _lock_pending(customer.pk)
        customer.status = User.Status.REJECTED
        customer.save(update_fields=["status"])
        create_alert(
            recipient_id=customer.pk,
            title="Your application was not approved",
            body=reason or "We could not verify your details. Contact support for help.",
            level=Notification.Level.DANGER,
        )
    logger.info("Rejected application %s", customer.pk)
    return customer
