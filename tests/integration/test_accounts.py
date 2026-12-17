from unittest.mock import patch

import pytest
from django.core import mail
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.test import Client
from django.urls import resolve, reverse
from PIL import Image

from accounts.models import OTP, MemberContact, NextOfKin, Profile, User
from accounts.services import (
    OTP_MAX_ATTEMPTS,
    OTP_MAX_PER_HOUR,
    OTPError,
    deactivate_customers,
    issue_contact_otp,
    save_primary_contact,
    unblock_customers,
    verify_contact_otp,
)
from loans.services import apply_for_loan
from tests.factories import CustomerFactory
from tests.uploads import jpeg

pytestmark = pytest.mark.django_db

APPLICATION = {
    "username": "newbie", "first_name": "New", "last_name": "Customer", "email": "new@example.com",
    "password1": "S3cure-pass-phrase", "password2": "S3cure-pass-phrase",
}


@pytest.mark.parametrize("name", ["login", "register", "password-reset", "password-reset-done",
                                  "password-reset-complete"])
def test_public_pages_render(client, name):
    assert client.get(reverse(f"accounts:{name}")).status_code == 200


@pytest.mark.parametrize("name", ["accounts:profile-detail", "accounts:profile-update", "accounts:account-update",
                                  "bank:dashboard", "bank:deposit-money", "bank:withdraw-money", "bank:send-money"])
def test_private_pages_require_sign_in(client, name):
    url = reverse(name)
    response = client.get(url)
    assert response.status_code == 302
    assert response["Location"] == f"{reverse('accounts:login')}?next={url}"


@pytest.mark.parametrize(("name", "view"), [("login", "AccountLoginView"), ("register", "AccountRegisterView")])
def test_urls_resolve_to_their_views(name, view):
    assert resolve(reverse(f"accounts:{name}")).func.view_class.__name__ == view


def test_sign_up_leads_to_kyc_and_cannot_transact(client):
    response = client.post(reverse("accounts:register"), APPLICATION)
    assert response["Location"] == reverse("accounts:kyc")
    applicant = User.objects.get(email="new@example.com")
    assert (applicant.kyc_status, applicant.bank_accounts.exists(), applicant.cards.exists()) == (None, False, False)

    dashboard = client.get(reverse("bank:dashboard")).content.decode()
    assert "Verify your identity to open your account." in dashboard
    assert 'data-modal-open="depositModal" disabled' in dashboard


@pytest.mark.parametrize("missing", ["email", "first_name", "last_name"])
def test_names_and_email_are_required_to_sign_up(client, missing):
    client.post(reverse("accounts:register"), {k: v for k, v in APPLICATION.items() if k != missing})
    assert not User.objects.filter(email=APPLICATION["email"]).exists()


def test_wrong_password_redisplays_the_form(client, customer):
    response = client.post(reverse("accounts:login"), {"username": customer.email, "password": "nope"})
    assert response.status_code == 200
    assert "accounts/login.html" in [t.name for t in response.templates]


def test_logout_returns_to_login(customer_client):
    assert customer_client.post(reverse("accounts:logout"))["Location"] == reverse("accounts:login")


def test_signing_in_elsewhere_ends_the_previous_session(customer, password):
    first, second = Client(), Client()
    assert first.login(email=customer.email, password=password)
    assert second.login(email=customer.email, password=password)

    assert first.get(reverse("bank:dashboard")).status_code == 302
    assert second.get(reverse("bank:dashboard")).status_code == 200
    customer.refresh_from_db()
    assert customer.session_key == second.session.session_key


def test_a_sign_in_that_raced_the_previous_one_is_signed_out_on_its_next_request(customer, password):
    first, second = Client(), Client()
    assert first.login(email=customer.email, password=password)
    with patch("accounts.sessions.SessionStore.delete"):
        assert second.login(email=customer.email, password=password)

    response = first.get(reverse("bank:dashboard"))
    assert response["Location"] == f"{reverse('accounts:login')}?reason=replaced"
    assert second.get(reverse("bank:dashboard")).status_code == 200


def test_changing_your_password_keeps_you_signed_in(client, customer, password):
    assert client.login(email=customer.email, password=password)
    client.post(reverse("accounts:password-change"), {
        "old_password": password, "new_password1": "N3w-Passw0rd!xyz", "new_password2": "N3w-Passw0rd!xyz"})
    assert client.get(reverse("bank:dashboard")).status_code == 200
    customer.refresh_from_db()
    assert customer.session_key == client.session.session_key


def test_a_session_from_before_tracking_is_adopted(customer_client, customer):
    User.objects.filter(pk=customer.pk).update(session_key="")
    assert customer_client.get(reverse("bank:dashboard")).status_code == 200
    customer.refresh_from_db()
    assert customer.session_key == customer_client.session.session_key


@pytest.mark.parametrize("name", ["accounts:profile-detail", "accounts:profile-update"])
def test_profile_pages_never_show_another_customer(customer_client, name):
    other = CustomerFactory()
    assert other.email not in customer_client.get(reverse(name)).content.decode()


def test_profile_shows_the_signed_in_customer(customer_client, customer):
    assert customer.email in customer_client.get(reverse("accounts:profile-detail")).content.decode()


def test_contact_otp_is_shown_and_confirms_the_contact(customer_client, customer):
    contact = MemberContact.objects.create(profile=customer.profile, contact_value="+254700000050", is_primary=True)
    response = customer_client.post(reverse("accounts:contact-otp-generate", args=[contact.pk]))
    otp = OTP.objects.get(contact=contact)
    assert response.status_code == 302 and str(otp.pk) in response["Location"]
    page = customer_client.get(response["Location"]).content.decode()
    assert otp.code in page and "Enter this code below" in page

    wrong_code = "000000" if otp.code != "000000" else "000001"
    response = customer_client.post(reverse("accounts:contact-verify", args=[contact.pk]), {"code": wrong_code})
    otp.refresh_from_db()
    assert response.status_code == 302 and otp.attempts == 1

    response = customer_client.post(reverse("accounts:contact-verify", args=[contact.pk]), {"code": otp.code})
    contact.refresh_from_db()
    otp.refresh_from_db()
    assert response.status_code == 302 and contact.confirmed and otp.used_at is not None


def test_a_code_stops_working_after_too_many_wrong_tries(customer):
    contact = save_primary_contact(customer.profile, "+254700000051")
    otp = issue_contact_otp(contact)
    wrong = "000000" if otp.code != "000000" else "000001"
    for _ in range(OTP_MAX_ATTEMPTS):
        with pytest.raises(OTPError, match="incorrect"):
            verify_contact_otp(contact, wrong)
    with pytest.raises(OTPError, match="new verification code"):
        verify_contact_otp(contact, otp.code)
    contact.refresh_from_db()
    assert not contact.confirmed


def test_codes_are_rationed_so_guessing_stays_capped(customer):
    contact = save_primary_contact(customer.profile, "+254700000052")
    for _ in range(OTP_MAX_PER_HOUR):
        issue_contact_otp(contact)
    with pytest.raises(OTPError, match="Too many codes"):
        issue_contact_otp(contact)
    assert contact.otps.filter(used_at__isnull=True).count() == 1


def test_a_changed_number_must_be_confirmed_again(customer):
    contact = save_primary_contact(customer.profile, "+254700000053")
    otp = issue_contact_otp(contact)
    save_primary_contact(customer.profile, "+254700000054")
    with pytest.raises(OTPError, match="new verification code"):
        verify_contact_otp(contact, otp.code)

    verify_contact_otp(contact, issue_contact_otp(contact).code)
    save_primary_contact(customer.profile, "+254700000055")
    contact.refresh_from_db()
    assert (contact.contact_value, contact.confirmed) == ("+254700000055", False)
    assert customer.profile.contacts.count() == 1


def test_a_customer_cannot_verify_someone_elses_contact(customer_client):
    contact = save_primary_contact(CustomerFactory().profile, "+254700000056")
    assert customer_client.post(reverse("accounts:contact-otp-generate", args=[contact.pk])).status_code == 404
    assert not contact.otps.exists()


def kin_form(phone, **details):
    form = {"first_name": "Amina", "last_name": "Wanjiru", "address": "Kilimani", "city": "Nairobi",
            "next_of_kin-TOTAL_FORMS": "1", "next_of_kin-INITIAL_FORMS": "0", "next_of_kin-MIN_NUM_FORMS": "0",
            "next_of_kin-MAX_NUM_FORMS": "1000", "next_of_kin-0-full_name": "Wanjiku Mwangi",
            "next_of_kin-0-relationship": "parent", "next_of_kin-0-phone_number": phone}
    return form | details


def test_a_profile_cannot_take_another_customers_phone_number(customer_client, customer):
    MemberContact.objects.create(profile=CustomerFactory().profile, contact_value="+254700000009", is_primary=True)
    response = customer_client.post(reverse("accounts:profile-update"),
                                    kin_form("+254711000000", phone_number="0700 000 009"))
    assert response.context["form"].errors["phone_number"] == ["This phone number belongs to another customer."]


def test_next_of_kin_phone_numbers_must_be_real_numbers(customer_client, customer):
    response = customer_client.post(reverse("accounts:profile-update"), kin_form("call me"))
    assert response.context["next_of_kin_formset"].errors[0]["phone_number"] == [
        "Enter a phone number such as +254712345678."]
    assert not customer.profile.next_of_kin.exists()


def test_profile_update_saves_details_and_next_of_kin(customer_client, customer):
    kin = [("Wanjiku Mwangi", "parent", "+254700000001", ""), ("Kamau Mwangi", "sibling", "+254700000002", "k@example.com")]
    form = {"first_name": "Amina", "last_name": "Wanjiru", "phone_number": "+254700000001", "address": "Kilimani",
            "city": "Nairobi", "postal_code": "00100", "next_of_kin-TOTAL_FORMS": str(len(kin)),
            "next_of_kin-INITIAL_FORMS": "0", "next_of_kin-MIN_NUM_FORMS": "0", "next_of_kin-MAX_NUM_FORMS": "1000"}
    for i, (name, relationship, phone, email) in enumerate(kin):
        form |= {f"next_of_kin-{i}-full_name": name, f"next_of_kin-{i}-relationship": relationship,
                 f"next_of_kin-{i}-phone_number": phone, f"next_of_kin-{i}-email": email}

    assert customer_client.post(reverse("accounts:profile-update"), form)["Location"] == reverse("accounts:profile-detail")
    profile = User.objects.get(pk=customer.pk).profile
    assert profile.postal_code == "00100"
    assert list(profile.next_of_kin.values_list("full_name", flat=True)) == [k[0] for k in kin]

    page = customer_client.get(reverse("accounts:profile-detail")).content.decode()
    assert "Amina Wanjiru" in page and "Hi, Amina" in page


def profile_form(**extra):
    return {"first_name": "Amina", "last_name": "Wanjiru", "next_of_kin-TOTAL_FORMS": "0",
            "next_of_kin-INITIAL_FORMS": "0", "next_of_kin-MIN_NUM_FORMS": "0", "next_of_kin-MAX_NUM_FORMS": "1000",
            **extra}


def upload_photo(client, upload, *, commit):
    with commit(execute=True):
        client.post(reverse("accounts:profile-update"), profile_form(profile_image=upload))


def test_a_profile_photo_is_shrunk_and_shown(customer_client, customer, django_capture_on_commit_callbacks):
    upload_photo(customer_client, jpeg(gps=True), commit=django_capture_on_commit_callbacks)
    photo = Profile.objects.get(user=customer).profile_image
    assert photo.name.startswith(f"profiles/{customer.pk}/")
    with Image.open(photo) as image:
        assert max(image.size) == 300 and not image.getexif()
    assert f'<img src="{photo.url}"' in customer_client.get(reverse("bank:dashboard")).content.decode()


def test_replacing_or_clearing_a_photo_deletes_the_old_file(customer_client, customer,
                                                           django_capture_on_commit_callbacks):
    upload_photo(customer_client, jpeg(), commit=django_capture_on_commit_callbacks)
    first = Profile.objects.get(user=customer).profile_image
    upload_photo(customer_client, jpeg("new.jpg"), commit=django_capture_on_commit_callbacks)
    second = Profile.objects.get(user=customer).profile_image
    assert second.name != first.name and second.storage.exists(second.name)
    assert not first.storage.exists(first.name)

    with django_capture_on_commit_callbacks(execute=True):
        customer_client.post(reverse("accounts:profile-update"), profile_form(**{"profile_image-clear": "on"}))
    assert not Profile.objects.get(user=customer).profile_image
    assert not second.storage.exists(second.name)


def test_deleting_a_profile_deletes_its_photo(customer, django_capture_on_commit_callbacks):
    profile = customer.profile
    profile.profile_image = ContentFile(jpeg().read(), name="me.jpg")
    profile.save()
    name, storage = profile.profile_image.name, profile.profile_image.storage
    with django_capture_on_commit_callbacks(execute=True):
        profile.delete()
    assert not storage.exists(name)


def test_a_rolled_back_change_keeps_the_photo(customer):
    profile = customer.profile
    profile.profile_image = ContentFile(jpeg().read(), name="me.jpg")
    profile.save()
    name, storage = profile.profile_image.name, profile.profile_image.storage
    with pytest.raises(RuntimeError), transaction.atomic():
        profile.profile_image = ContentFile(jpeg().read(), name="new.jpg")
        profile.save()
        raise RuntimeError
    assert storage.exists(name)


def test_a_profile_photo_must_be_an_image(customer_client, customer):
    fake = SimpleUploadedFile("me.png", b"<html></html>", content_type="image/png")
    response = customer_client.post(reverse("accounts:profile-update"), profile_form(profile_image=fake))
    assert response.status_code == 200 and response.context["form"].errors["profile_image"]
    assert not Profile.objects.get(user=customer).profile_image


def test_account_and_profile_names_stay_in_sync(customer):
    customer.first_name, customer.last_name = "Amina", "Njeri"
    customer.save()
    customer.profile.refresh_from_db()
    assert (customer.profile.first_name, customer.profile.last_name) == ("Amina", "Njeri")


def test_deactivation_needs_the_password_and_keeps_records(customer_client, customer, password):
    NextOfKin.objects.create(profile=customer.profile, full_name="Wanjiku", relationship="parent", phone_number="1")
    url = reverse("accounts:account-deactivate")
    assert customer_client.post(url, {"password": "wrong", "confirm": "on"}).status_code == 200
    assert User.objects.get(pk=customer.pk).is_active

    assert customer_client.post(url, {"password": password, "confirm": "on"})["Location"] == reverse("accounts:login")
    customer.refresh_from_db()
    assert not customer.is_active and customer.deactivated_at
    assert customer.profile.next_of_kin.count() == 1


def test_deactivation_is_blocked_by_an_open_loan(customer_client, customer, account, password):
    apply_for_loan(account=account, principal="5000", term_months=6, purpose="x")
    response = customer_client.post(reverse("accounts:account-deactivate"), {"password": password, "confirm": "on"})
    assert "Repay your loan" in response.content.decode()
    assert User.objects.get(pk=customer.pk).is_active


def test_password_reset_sends_a_branded_email(client, customer):
    response = client.post(reverse("accounts:password-reset"), {"email": customer.email})
    assert response["Location"] == reverse("accounts:password-reset-done")
    [email] = mail.outbox
    assert email.to == [customer.email] and "reset" in email.subject.lower()


def test_signing_in_sends_a_login_alert(client, customer, password):
    client.post(reverse("accounts:login"), {"username": customer.email, "password": password},
                HTTP_USER_AGENT="Mozilla/5.0 (X11; Linux x86_64) Firefox/140.0")
    [email] = mail.outbox
    assert "login alert" in email.subject and "Firefox" in email.body


def test_deactivating_customers_skips_those_already_inactive(db):
    active, inactive = CustomerFactory(), CustomerFactory(is_active=False)
    assert deactivate_customers(User.objects.filter(pk__in=[active.pk, inactive.pk])) == 1
    active.refresh_from_db()
    assert not active.is_active and active.deactivated_at


def test_unblocking_customers_counts_only_those_blocked(db):
    blocked, clear = CustomerFactory(is_blocked=True), CustomerFactory()
    assert unblock_customers(User.objects.filter(pk__in=[blocked.pk, clear.pk])) == 1
    assert not User.objects.filter(is_blocked=True).exists()
