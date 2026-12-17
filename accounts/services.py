"""Changes to customers and their profiles that views and the admin share."""
import secrets
from datetime import timedelta

from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from .models import OTP, MemberContact, Profile

PHONE_TAKEN = _("This phone number belongs to another customer.")
OTP_LIFETIME = timedelta(minutes=10)
OTP_MAX_ATTEMPTS = 5
OTP_MAX_PER_HOUR = 3


class OTPError(Exception):
    pass


def _ensure_verifiable(contact: MemberContact) -> None:
    if not contact.active or not contact.valid:
        raise OTPError(_("This contact cannot be verified."))
    if contact.confirmed:
        raise OTPError(_("This contact is already confirmed."))


def issue_contact_otp(contact: MemberContact) -> OTP:
    """A new code for `contact`, replacing any it had. At most OTP_MAX_PER_HOUR an hour, so guessing stays
    capped at OTP_MAX_ATTEMPTS tries per code."""
    now = timezone.now()
    with transaction.atomic():
        contact = MemberContact.objects.select_for_update().get(pk=contact.pk)
        _ensure_verifiable(contact)
        if contact.otps.filter(created__gt=now - timedelta(hours=1)).count() >= OTP_MAX_PER_HOUR:
            raise OTPError(_("Too many codes asked for. Try again in an hour."))
        contact.otps.filter(used_at__isnull=True).update(used_at=now)
        return OTP.objects.create(contact=contact, code=f"{secrets.randbelow(1_000_000):06d}",
                                  expires_at=now + OTP_LIFETIME)


def _check_code(contact: MemberContact, code: str, now) -> str | None:
    """Confirm `contact` if `code` is its live code; otherwise count the try and return why it failed."""
    contact = MemberContact.objects.select_for_update().get(pk=contact.pk)
    try:
        _ensure_verifiable(contact)
    except OTPError as error:
        return str(error)
    otp = contact.otps.select_for_update().filter(used_at__isnull=True, expires_at__gt=now).first()
    if otp is None:
        return _("Ask for a new verification code and try again.")
    if not secrets.compare_digest(otp.code, code):
        otp.attempts += 1
        if otp.attempts >= OTP_MAX_ATTEMPTS:
            otp.used_at = now
        otp.save(update_fields=["attempts", "used_at"])
        return _("That verification code is incorrect.")
    otp.used_at = now
    otp.save(update_fields=["used_at"])
    contact.confirmed = True
    contact.save(update_fields=["confirmed", "updated"])
    return None


def verify_contact_otp(contact: MemberContact, code: str) -> None:
    """Confirm `contact` with `code`. A wrong code still counts against the code's tries."""
    with transaction.atomic():
        failure = _check_code(contact, code, timezone.now())
    if failure:
        raise OTPError(failure)


def phone_in_use(phone_number, *, by_other_than) -> bool:
    """Whether a customer other than `by_other_than` already has `phone_number`."""
    return bool(phone_number) and MemberContact.objects.filter(contact_value=phone_number).exclude(
        profile__user_id=by_other_than.pk).exists()


def save_primary_contact(profile: Profile, contact_value) -> MemberContact | None:
    """Make `contact_value` the profile's primary number, or remove the primary one when it is empty. A number
    the profile already has keeps its confirmation; a new one starts unconfirmed."""
    if not contact_value:
        profile.contacts.filter(is_primary=True).delete()
        return None
    contact = profile.contacts.filter(contact_value=contact_value).first()
    if contact is None:
        contact = profile.contacts.filter(is_primary=True).first()
        if contact is None:
            return MemberContact.objects.create(profile=profile, contact_value=contact_value, is_primary=True)
        contact.otps.filter(used_at__isnull=True).update(used_at=timezone.now())
        contact.contact_value, contact.confirmed = contact_value, False
    else:
        profile.contacts.filter(is_primary=True).exclude(pk=contact.pk).update(is_primary=False)
        contact.is_primary = True
    contact.active = contact.valid = True
    contact.save()
    return contact


def update_profile(form, next_of_kin) -> Profile:
    """Save a valid profile form and next-of-kin formset together, or neither."""
    with transaction.atomic():
        profile = form.save()
        save_primary_contact(profile, form.cleaned_data.get("phone_number"))
        next_of_kin.instance = profile
        next_of_kin.save()
    return profile


def deactivate_customers(customers) -> int:
    """Deactivate the active customers among `customers`; returns how many."""
    count = 0
    for customer in customers.filter(is_active=True).iterator():
        customer.deactivate()
        count += 1
    return count


def unblock_customers(customers) -> int:
    """Lift the fraud block on `customers`; returns how many were blocked."""
    return customers.filter(is_blocked=True).update(is_blocked=False)
