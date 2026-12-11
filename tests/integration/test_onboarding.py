from uuid import uuid4

import pytest
from django.urls import reverse

from accounts.models import User
from accounts.validators import luhn_checksum_ok
from bank.models import BankAccount, Beneficiary, Card, Notification
from bank.services.beneficiaries import BeneficiaryError, add_beneficiary
from bank.services.onboarding import ApplicationError, approve_application, open_bank_account, reject_application
from tests.factories import BankAccountFactory, BeneficiaryFactory, CustomerFactory

pytestmark = pytest.mark.django_db


class TestApplications:
    def test_approval_opens_a_first_account_and_issues_a_valid_card(self):
        applicant = CustomerFactory(pending=True)
        account = approve_application(applicant)
        card = Card.objects.get(account=account)
        applicant.refresh_from_db()
        assert applicant.status == User.Status.ACTIVE and account.status == BankAccount.Status.ACTIVE
        assert account.primary_holder() == applicant and account.type == BankAccount.Type.SAVINGS
        assert account.number.startswith("01") and len(account.number) == 12
        assert card.holder == applicant and card.status == Card.Status.ACTIVE
        assert luhn_checksum_ok(card.decrypt_number())
        assert Notification.objects.filter(recipient=applicant, title="Your account is open").exists()

    def test_a_customer_can_hold_several_accounts(self, customer, account):
        current = open_bank_account(customer, BankAccount.Type.CURRENT)
        assert set(BankAccount.objects.held_by(customer)) == {account, current}
        assert current.number != account.number

    def test_rejection_notifies_and_applications_are_decided_once(self):
        applicant = reject_application(CustomerFactory(pending=True), reason="ID mismatch")
        assert applicant.status == User.Status.REJECTED
        assert Notification.objects.filter(recipient=applicant, body="ID mismatch").exists()
        with pytest.raises(ApplicationError):
            approve_application(applicant)

    def test_staff_open_accounts_from_the_application_queue(self, staff_client):
        applicant = CustomerFactory(pending=True)
        queue = staff_client.get(reverse("admin:accounts_user_changelist"), {"status__exact": "pending"})
        assert applicant.username in queue.content.decode()

        staff_client.get(reverse("admin:accounts_user_approve_application_row", args=[applicant.pk]))
        applicant.refresh_from_db()
        assert applicant.status == User.Status.ACTIVE and applicant.bank_accounts.exists() and applicant.cards.exists()

    @pytest.mark.parametrize("name", ["bank:beneficiaries", "bank:cards", "loans:index"])
    def test_applicants_are_sent_back_to_the_dashboard(self, client, name):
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

    def test_only_freeze_and_unfreeze_are_routable(self, customer_client, customer):
        assert customer_client.post(f"/cards/{customer.cards.get().pk}/cancel/").status_code == 404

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
