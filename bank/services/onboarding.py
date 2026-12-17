"""Know-your-customer review and account opening. A customer signs up, then submits KYC; staff
approve it (opening the first account they chose), ask for changes, or reject it. Cards are issued
on request, in bank.services.cards."""
from __future__ import annotations

import logging
import secrets

from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from accounts.models import KYC, Profile, User
from accounts.policies import ensure_not_own
from accounts.services import PHONE_TAKEN, phone_in_use, save_primary_contact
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


class KYCError(Exception):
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


def submit_kyc(user: User, *, details: dict, contact: dict) -> KYC:
    """Record `user`'s KYC `details` (KYC fields) and `contact` (Profile fields) for review. A first
    submission creates the record; after staff ask for changes, resubmitting updates it."""
    with transaction.atomic():
        User.objects.select_for_update().filter(pk=user.pk).first()
        kyc = KYC.objects.filter(user=user).first()
        if kyc and kyc.status != KYC.Status.CHANGES_REQUESTED:
            raise KYCError({
                KYC.Status.SUBMITTED: _("Your details are already being reviewed."),
                KYC.Status.APPROVED: _("Your details are already verified."),
                KYC.Status.REJECTED: _("Your application was not approved. Contact support for help."),
            }[kyc.status])
        if phone_in_use(contact.get("phone_number"), by_other_than=user):
            raise KYCError(str(PHONE_TAKEN))
        kyc = kyc or KYC(user=user)
        for field, value in details.items():
            setattr(kyc, field, value)
        kyc.status, kyc.submitted_at, kyc.review_note = KYC.Status.SUBMITTED, timezone.now(), ""
        kyc.save()
        profile = Profile.objects.get(user=user)
        save_primary_contact(profile, contact.get("phone_number"))
        Profile.objects.filter(user=user).update(**{key: value for key, value in contact.items()
                                                    if key != "phone_number"})
        create_alert(recipient_id=user.pk, title="We're checking your details",
                     body="Thanks. We'll verify your identity and let you know here, usually within one working day.")
    logger.info("KYC submitted by %s", user.pk)
    return kyc


def _lock_submitted(kyc: KYC) -> KYC:
    kyc = KYC.objects.select_for_update().select_related("user").get(pk=kyc.pk)
    if kyc.status != KYC.Status.SUBMITTED:
        raise KYCError(_("%(username)s's details are not waiting for review.") % {"username": kyc.user.username})
    return kyc


def _decided(kyc: KYC, status: str, reviewer, note: str = "", risk: str = "") -> None:
    kyc.status, kyc.reviewed_by, kyc.reviewed_at, kyc.review_note = status, reviewer, timezone.now(), note
    kyc.risk_rating = risk or kyc.risk_rating
    kyc.save(update_fields=["status", "reviewed_by", "reviewed_at", "review_note", "risk_rating"])


def _required_note(note: str) -> str:
    note = (note or "").strip()
    if not note:
        raise KYCError(_("Tell the customer why."))
    return note


def approve_kyc(kyc: KYC, *, reviewer=None, risk: str = "") -> BankAccount:
    """Verify the customer and open the first account they asked for."""
    ensure_not_own(reviewer, customers=(kyc.user_id,), subject="account application")
    with transaction.atomic():
        kyc = _lock_submitted(kyc)
        if risk and risk not in KYC.Risk.values:
            raise KYCError(_("Choose a risk rating."))
        _decided(kyc, KYC.Status.APPROVED, reviewer, risk=risk or kyc.suggested_risk)
        account = open_bank_account(kyc.user, kyc.first_account_type)
        create_alert(
            recipient_id=kyc.user_id,
            title="Your account is open",
            body=f"You're verified. {account.get_type_display()} account {account.number} is ready. Get a virtual "
                 "debit card for it under Cards whenever you need one.",
            level=Notification.Level.SUCCESS,
        )
    logger.info("KYC approved for %s; opened account %s", kyc.user_id, account.pk)
    return account


def request_kyc_changes(kyc: KYC, *, reviewer=None, note: str) -> KYC:
    note = _required_note(note)
    ensure_not_own(reviewer, customers=(kyc.user_id,), subject="account application")
    with transaction.atomic():
        kyc = _lock_submitted(kyc)
        _decided(kyc, KYC.Status.CHANGES_REQUESTED, reviewer, note)
        create_alert(recipient_id=kyc.user_id, title="Please update your details", body=note,
                     level=Notification.Level.WARNING)
    return kyc


def reject_kyc(kyc: KYC, *, reviewer=None, note: str) -> KYC:
    note = _required_note(note)
    ensure_not_own(reviewer, customers=(kyc.user_id,), subject="account application")
    with transaction.atomic():
        kyc = _lock_submitted(kyc)
        _decided(kyc, KYC.Status.REJECTED, reviewer, note)
        create_alert(recipient_id=kyc.user_id, title="Your application was not approved", body=note,
                     level=Notification.Level.DANGER)
    logger.info("KYC rejected for %s", kyc.user_id)
    return kyc
