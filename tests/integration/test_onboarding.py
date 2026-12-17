from uuid import uuid4

import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import storages
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from accounts.models import KYC, MemberContact, User
from accounts.validators import luhn_checksum_ok
from bank.models import AccountHolder, BankAccount, Beneficiary, Card, Notification
from bank.services.beneficiaries import BeneficiaryError, add_beneficiary
from bank.services.cards import CardRequestError, request_card
from bank.services.onboarding import (
    KYCError,
    approve_kyc,
    open_bank_account,
    reject_kyc,
    request_kyc_changes,
    submit_kyc,
)
from tests.factories import BankAccountFactory, BeneficiaryFactory, CustomerFactory, KYCFactory
from tests.uploads import documents, jpeg

pytestmark = pytest.mark.django_db


KYC_FORM = {
    "id_type": "national_id", "id_number": "3123 4567", "date_of_birth": "1992-03-04", "kra_pin": "a123456789b",
    "occupation": "Nurse", "employer": "Kenyatta Hospital", "source_of_funds": "salary", "monthly_income": "50k_100k",
    "first_account_type": "current", "phone_number": "+254712345678", "address": "4 Ngong Road",
    "city": "Nairobi", "declaration": "on",
}


def submitted(**overrides) -> KYC:
    return CustomerFactory(pending=True, **{f"kyc__{k}": v for k, v in overrides.items()}).kyc


class TestKYCForm:
    def test_customers_submit_their_details_for_review(self, client):
        applicant = CustomerFactory(unverified=True)
        client.force_login(applicant)
        assert client.post(reverse("accounts:kyc"), {**KYC_FORM, **documents()})["Location"] == reverse("bank:dashboard")
        kyc = KYC.objects.get(user=applicant)
        assert kyc.id_front.name.startswith(f"kyc/{applicant.pk}/") and kyc.id_front.name.endswith(".pdf")
        assert kyc.selfie.storage is storages["kyc"] and kyc.id_back.read()[:2] == b"\xff\xd8"
        assert (kyc.status, kyc.id_number, kyc.kra_pin) == (KYC.Status.SUBMITTED, "31234567", "A123456789B")
        applicant.profile.refresh_from_db()
        assert (applicant.profile.phone_number, applicant.profile.city) == ("+254712345678", "Nairobi")
        assert "checking your details" in client.get(reverse("bank:dashboard")).content.decode()

    @pytest.mark.parametrize(("field", "value"), [
        ("date_of_birth", "2015-01-01"), ("kra_pin", "123"), ("phone_number", "call me"), ("declaration", ""),
    ])
    def test_invalid_details_are_refused(self, client, field, value):
        applicant = CustomerFactory(unverified=True)
        client.force_login(applicant)
        response = client.post(reverse("accounts:kyc"), {**KYC_FORM, **documents(), field: value})
        assert response.status_code == 200 and response.context["form"].errors[field]
        assert not KYC.objects.filter(user=applicant).exists()

    def test_an_id_document_belongs_to_one_customer(self, client):
        KYCFactory(id_number="31234567")
        client.force_login(CustomerFactory(unverified=True))
        response = client.post(reverse("accounts:kyc"), {**KYC_FORM, **documents()})
        assert "already exists" in str(response.context["form"].errors)

    def test_a_phone_number_belongs_to_one_customer_however_it_is_written(self, client):
        MemberContact.objects.create(profile=CustomerFactory().profile, contact_value="+254712345678", is_primary=True)
        applicant = CustomerFactory(unverified=True)
        client.force_login(applicant)
        response = client.post(reverse("accounts:kyc"), {**KYC_FORM, **documents(), "phone_number": "0712 345 678"})
        assert response.context["form"].errors["phone_number"] == ["This phone number belongs to another customer."]
        with pytest.raises(KYCError, match="another customer"):
            submit_kyc(applicant, details={}, contact={"phone_number": "+254712345678"})

    def test_phone_numbers_are_stored_in_one_format(self, client):
        applicant = CustomerFactory(unverified=True)
        client.force_login(applicant)
        client.post(reverse("accounts:kyc"), {**KYC_FORM, **documents(), "phone_number": "0712 345 678"})
        applicant.profile.refresh_from_db()
        assert applicant.profile.phone_number.as_e164 == "+254712345678"

    def test_submitted_details_are_shown_not_editable(self, client):
        kyc = submitted()
        client.force_login(kyc.user)
        page = client.get(reverse("accounts:kyc")).content.decode()
        assert kyc.id_number in page and 'name="id_number"' not in page
        client.post(reverse("accounts:kyc"), {**KYC_FORM, "occupation": "Pilot"})
        assert KYC.objects.get(pk=kyc.pk).occupation == "Teacher"

    def test_customers_fix_their_details_when_asked(self, client, staff):
        kyc = request_kyc_changes(submitted(), reviewer=staff, note="The ID photo is blurred.")
        client.force_login(kyc.user)
        assert "The ID photo is blurred." in client.get(reverse("accounts:kyc")).content.decode()
        client.post(reverse("accounts:kyc"), {**KYC_FORM, **documents(), "id_number": kyc.id_number,
                                              "occupation": "Pilot"})
        kyc.refresh_from_db()
        assert (kyc.status, kyc.occupation, kyc.review_note) == (KYC.Status.SUBMITTED, "Pilot", "")


class TestKYCDocuments:
    @pytest.fixture
    def applicant(self, client):
        applicant = CustomerFactory(unverified=True)
        client.force_login(applicant)
        return applicant

    @pytest.mark.parametrize("missing", ["id_front", "id_back", "selfie"])
    def test_the_documents_are_required(self, client, applicant, missing):
        files = {k: v for k, v in documents().items() if k != missing}
        response = client.post(reverse("accounts:kyc"), {**KYC_FORM, **files})
        assert response.context["form"].errors[missing] and not KYC.objects.filter(user=applicant).exists()

    def test_a_passport_has_no_back(self, client, applicant):
        files = {k: v for k, v in documents().items() if k != "id_back"}
        client.post(reverse("accounts:kyc"), {**KYC_FORM, **files, "id_type": "passport", "id_number": "AK123456"})
        assert KYC.objects.get(user=applicant).id_back.name == ""

    def test_a_fake_image_is_refused(self, client, applicant):
        fake = SimpleUploadedFile("selfie.jpg", b"#!/bin/sh\necho hi", content_type="image/jpeg")
        response = client.post(reverse("accounts:kyc"), {**KYC_FORM, **documents(), "selfie": fake})
        assert response.context["form"].errors["selfie"] == ["That file isn't an image we can read."]

    def test_resubmitting_keeps_documents_unless_replaced(self, client, staff, django_capture_on_commit_callbacks):
        kyc = KYCFactory(status=KYC.Status.SUBMITTED, id_front=ContentFile(b"%PDF-1.4", name="a.pdf"),
                         id_back=ContentFile(b"%PDF-1.4", name="b.pdf"), selfie=ContentFile(b"x", name="c.jpg"))
        kept, replaced = kyc.id_front.name, kyc.selfie.name
        request_kyc_changes(kyc, reviewer=staff, note="Selfie is blurred.")
        client.force_login(kyc.user)
        with django_capture_on_commit_callbacks(execute=True):
            client.post(reverse("accounts:kyc"), {**KYC_FORM, "id_number": kyc.id_number, "kra_pin": kyc.kra_pin,
                                                  "selfie": jpeg("new.jpg")})
        kyc.refresh_from_db()
        assert kyc.status == KYC.Status.SUBMITTED and kyc.id_front.name == kept
        assert kyc.selfie.name.endswith(".jpg") and kyc.selfie.name != replaced
        assert kyc.selfie.storage.exists(replaced), "replaced KYC documents are retained"

    def test_reviewers_see_the_documents_behind_links(self, staff_client):
        kyc = KYCFactory(status=KYC.Status.SUBMITTED, id_front=ContentFile(b"%PDF-1.4", name="a.pdf"),
                         selfie=ContentFile(jpeg().read(), name="c.jpg"))
        page = staff_client.get(reverse("admin:accounts_kyc_change", args=[kyc.pk])).content.decode()
        assert kyc.id_front.url in page and "Open PDF" in page and f'<img src="{kyc.selfie.url}"' in page


class TestKYCReview:
    def test_approval_opens_the_chosen_account_without_a_card(self, staff):
        kyc = submitted(first_account_type=BankAccount.Type.CURRENT)
        account = approve_kyc(kyc, reviewer=staff, risk=KYC.Risk.MEDIUM)
        kyc.refresh_from_db()
        assert (kyc.status, kyc.risk_rating, kyc.reviewed_by) == (KYC.Status.APPROVED, KYC.Risk.MEDIUM, staff)
        assert kyc.user.is_verified and account.status == BankAccount.Status.ACTIVE
        assert account.primary_holder() == kyc.user and account.type == BankAccount.Type.CURRENT
        assert account.number.startswith("01") and len(account.number) == 12
        assert not account.cards.exists()
        assert Notification.objects.filter(recipient=kyc.user, title="Your account is open").exists()

    @pytest.mark.parametrize(("pep", "income", "risk"), [
        (False, KYC.Income.UP_TO_100K, KYC.Risk.LOW), (False, KYC.Income.OVER_500K, KYC.Risk.MEDIUM),
        (True, KYC.Income.UNDER_50K, KYC.Risk.HIGH),
    ])
    def test_the_risk_rating_defaults_to_the_suggested_one(self, pep, income, risk):
        kyc = submitted(is_pep=pep, monthly_income=income)
        approve_kyc(kyc)
        kyc.refresh_from_db()
        assert kyc.risk_rating == risk

    def test_a_customer_can_hold_several_accounts(self, customer, account):
        current = open_bank_account(customer, BankAccount.Type.CURRENT)
        assert set(BankAccount.objects.held_by(customer)) == {account, current}
        assert current.number != account.number

    def test_rejection_notifies_and_kyc_is_decided_once(self, staff):
        kyc = reject_kyc(submitted(), reviewer=staff, note="ID mismatch")
        assert kyc.status == KYC.Status.REJECTED and not kyc.user.bank_accounts.exists()
        assert Notification.objects.filter(recipient=kyc.user, body="ID mismatch").exists()
        with pytest.raises(KYCError):
            approve_kyc(kyc)

    @pytest.mark.parametrize("decide", [request_kyc_changes, reject_kyc])
    def test_refusals_must_say_why(self, decide):
        with pytest.raises(KYCError, match="why"):
            decide(submitted(), note="  ")

    def test_staff_open_accounts_from_the_review_queue(self, staff_client):
        kyc = submitted()
        queue = staff_client.get(reverse("admin:accounts_kyc_changelist"), {"status__exact": "submitted"})
        assert kyc.id_number in queue.content.decode()
        assert staff_client.get(reverse("admin:accounts_kyc_change", args=[kyc.pk])).status_code == 200

        staff_client.post(reverse("admin:accounts_kyc_approve_kyc", args=[kyc.pk]), {"risk": "low", "_form_submitted": "on"})
        kyc.user.refresh_from_db()
        assert kyc.user.is_verified and kyc.user.bank_accounts.exists()

    def test_staff_ask_for_changes_from_the_admin(self, staff_client):
        kyc = submitted()
        staff_client.post(reverse("admin:accounts_kyc_request_changes", args=[kyc.pk]),
                          {"note": "Use your KRA PIN.", "_form_submitted": "on"})
        kyc.refresh_from_db()
        assert (kyc.status, kyc.review_note) == (KYC.Status.CHANGES_REQUESTED, "Use your KRA PIN.")

    @pytest.mark.parametrize("name", ["bank:beneficiaries", "bank:cards", "loans:index"])
    def test_unverified_customers_are_sent_back_to_the_dashboard(self, client, name):
        client.force_login(CustomerFactory(pending=True))
        assert client.get(reverse(name))["Location"] == reverse("bank:dashboard")


class TestCards:
    @pytest.mark.parametrize(("action", "start", "end"), [("freeze", Card.Status.ACTIVE, Card.Status.FROZEN),
                                                          ("unfreeze", Card.Status.FROZEN, Card.Status.ACTIVE)])
    def test_customers_freeze_and_unfreeze_their_cards(self, customer_client, customer, action, start, end):
        card = customer.cards.get()
        Card.objects.filter(pk=card.pk).update(status=start)
        customer_client.post(reverse("bank:card-action", args=[card.pk, action]))
        card.refresh_from_db()
        assert card.status == end

    def test_customers_cannot_touch_other_peoples_cards(self, customer_client):
        other_card = BankAccountFactory().cards.get()
        assert customer_client.post(reverse("bank:card-action", args=[other_card.pk, "freeze"])).status_code == 404
        assert Card.objects.get(pk=other_card.pk).status == Card.Status.ACTIVE

    def test_only_freeze_unfreeze_and_cancel_are_routable(self, customer_client, customer):
        assert customer_client.post(f"/cards/{customer.cards.get().pk}/delete/").status_code == 404

    def test_a_cancelled_card_stays_cancelled(self, customer_client, customer):
        card = customer.cards.get()
        customer_client.post(reverse("bank:card-action", args=[card.pk, "cancel"]))
        customer_client.post(reverse("bank:card-action", args=[card.pk, "unfreeze"]))
        assert Card.objects.get(pk=card.pk).status == Card.Status.CANCELLED

    def test_customers_get_a_valid_virtual_card_on_the_account_they_choose(self, customer_client, customer):
        current = BankAccountFactory(holder=customer, type=BankAccount.Type.CURRENT, card=False)
        assert customer_client.post(reverse("bank:cards"), {"account": current.pk})["Location"] == reverse("bank:cards")
        card = Card.objects.get(account=current)
        assert (card.holder, card.status) == (customer, Card.Status.ACTIVE)
        assert luhn_checksum_ok(card.decrypt_number())
        assert Notification.objects.filter(recipient=customer, title="Virtual card ready").exists()

    def test_one_live_card_per_holder_per_account(self, customer, account):
        with pytest.raises(CardRequestError, match="already have a card"):
            request_card(owner=customer, account_id=account.pk)
        account.cards.update(status=Card.Status.CANCELLED)
        assert request_card(owner=customer, account_id=account.pk).status == Card.Status.ACTIVE

    def test_the_form_offers_only_accounts_without_a_live_card(self, customer_client, customer, account):
        current = BankAccountFactory(holder=customer, type=BankAccount.Type.CURRENT, card=False)
        form = customer_client.get(reverse("bank:cards")).context["form"]
        assert list(form.fields["account"].queryset) == [current]
        response = customer_client.post(reverse("bank:cards"), {"account": account.pk})
        assert response.status_code == 200 and response.context["form"].errors["account"]

    def test_each_joint_holder_gets_their_own_card(self, customer, account):
        partner = CustomerFactory(account=False)
        AccountHolder.objects.create(account=account, customer=partner, role=AccountHolder.Role.JOINT)
        card = request_card(owner=partner, account_id=account.pk)
        assert card.holder == partner and account.cards.count() == 2

    @pytest.mark.parametrize("case", ["not_mine", "frozen_account", "blocked"])
    def test_cards_are_refused_where_they_should_be(self, customer, account, case):
        target = BankAccountFactory(card=False) if case == "not_mine" else account
        account.cards.update(status=Card.Status.CANCELLED)
        if case == "frozen_account":
            BankAccount.objects.filter(pk=account.pk).update(status=BankAccount.Status.FROZEN)
        if case == "blocked":
            User.objects.filter(pk=customer.pk).update(is_blocked=True)
        with pytest.raises(CardRequestError):
            request_card(owner=customer, account_id=target.pk)

    def test_a_blocked_customer_can_still_freeze_their_card(self, customer_client, customer):
        User.objects.filter(pk=customer.pk).update(is_blocked=True)
        card = customer.cards.get()
        assert customer_client.get(reverse("bank:cards")).status_code == 200
        customer_client.post(reverse("bank:card-action", args=[card.pk, "freeze"]))
        assert Card.objects.get(pk=card.pk).status == Card.Status.FROZEN

    def test_cards_page_lists_masked_numbers(self, customer_client, customer):
        page = customer_client.get(reverse("bank:cards")).content.decode()
        card = customer.cards.get()
        assert card.masked_number in page and card.decrypt_number() not in page


class TestBeneficiaries:
    @pytest.fixture
    def payee(self):
        return BankAccountFactory()

    def test_add_validates_account_numbers(self, customer, account, payee):
        add_beneficiary(owner=customer, account_number=payee.number, nickname="Landlord")
        for number, message in ((payee.number, "already"), (account.number, "own"),
                                ("019999999999", "No open account")):
            with pytest.raises(BeneficiaryError, match=message):
                add_beneficiary(owner=customer, account_number=number, nickname="x")

    def test_sending_can_save_the_payee_as_recently_used(self, customer_client, customer, account, payee):
        customer_client.post(reverse("bank:send-money"),
                             {"account": account.pk, "recipient": payee.number, "amount": "50",
                              "save_beneficiary": "on", "request_key": uuid4()})
        beneficiary = Beneficiary.objects.get(owner=customer)
        assert beneficiary.recipient == payee and beneficiary.last_used_at
        assert f'data-recipient="{payee.number}"' in customer_client.get(reverse("bank:dashboard")).content.decode()

    def test_removal_is_scoped_to_the_owner(self, customer_client, account):
        theirs = BeneficiaryFactory(recipient=account)
        customer_client.post(reverse("bank:beneficiary-delete", args=[theirs.pk]))
        assert Beneficiary.objects.filter(pk=theirs.pk).exists()

    def test_beneficiaries_page_adds_and_lists(self, customer_client, payee):
        response = customer_client.post(reverse("bank:beneficiaries"),
                                        {"account_number": payee.number, "nickname": "Mum"})
        assert response["Location"] == reverse("bank:beneficiaries")
        assert "Mum" in customer_client.get(reverse("bank:beneficiaries")).content.decode()
