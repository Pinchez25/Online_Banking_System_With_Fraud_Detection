from html import escape

import pytest
from django.urls import reverse

from accounts.models import User
from accounts.policies import SelfApprovalError
from bank.models import AccountHolder, AccountRequest, BankAccount, Notification
from bank.services.account_requests import (
    AccountRequestError,
    approve_account_request,
    cancel_request,
    reject_account_request,
    request_account,
    respond_to_invitation,
)
from tests.factories import BankAccountFactory, CustomerFactory

pytestmark = pytest.mark.django_db
SAVINGS, CURRENT = BankAccount.Type.SAVINGS, BankAccount.Type.CURRENT


@pytest.fixture
def partner():
    return CustomerFactory(first_name="Juma", last_name="Bakari")


def invite(customer, partner, account_type=SAVINGS) -> AccountRequest:
    return request_account(customer, account_type, co_holder_email=partner.email)


def agreed(customer, partner) -> AccountRequest:
    return respond_to_invitation(invite(customer, partner), partner, accept=True)


class TestPersonalAccounts:
    def test_a_verified_customer_opens_another_account_at_once(self, customer, account):
        request = request_account(customer, CURRENT)
        assert request.status == AccountRequest.Status.OPENED and request.account.type == CURRENT
        assert set(BankAccount.objects.held_by(customer)) == {account, request.account}
        assert request.account.primary_holder() == customer and not request.account.cards.exists()
        assert Notification.objects.filter(recipient=customer, title="New account opened").exists()

    @pytest.mark.parametrize("make", [
        lambda: CustomerFactory(pending=True),
        lambda: CustomerFactory(unverified=True),
        lambda: CustomerFactory(is_blocked=True),
    ])
    def test_unverified_or_blocked_customers_cannot_open_accounts(self, make):
        with pytest.raises(AccountRequestError):
            request_account(make(), SAVINGS)
        assert not AccountRequest.objects.exists()

    def test_customers_hold_at_most_the_configured_number_of_accounts(self, settings, customer):
        settings.BANK_ACCOUNTS = {"MAX_PER_CUSTOMER": 2}
        request_account(customer, CURRENT)
        with pytest.raises(AccountRequestError, match="most accounts"):
            request_account(customer, SAVINGS)

    def test_the_accounts_page_opens_one_and_makes_it_current(self, customer_client, customer):
        response = customer_client.post(reverse("bank:accounts"), {"type": CURRENT})
        assert response["Location"] == reverse("bank:accounts")
        current = BankAccount.objects.held_by(customer).get(type=CURRENT)
        page = customer_client.get(reverse("bank:dashboard")).content.decode()
        assert f"Current · {current.number}" in page


class TestJointAccounts:
    def test_the_co_holder_is_invited_then_the_bank_reviews(self, customer, partner, staff):
        request = invite(customer, partner)
        assert request.status == AccountRequest.Status.AWAITING_CO_HOLDER and request.account is None
        assert Notification.objects.filter(recipient=partner, title="Joint account invitation").exists()

        request = respond_to_invitation(request, partner, accept=True)
        assert request.status == AccountRequest.Status.UNDER_REVIEW
        account = approve_account_request(request, reviewer=staff)

        roles = dict(AccountHolder.objects.filter(account=account).values_list("customer", "role"))
        assert roles == {customer.pk: AccountHolder.Role.PRIMARY, partner.pk: AccountHolder.Role.JOINT}
        request.refresh_from_db()
        assert (request.status, request.account, request.decided_by) == (AccountRequest.Status.OPENED, account, staff)
        assert Notification.objects.filter(title="Joint account opened").count() == 2

    @pytest.mark.parametrize("email", ["nobody@example.com", "self"])
    def test_the_co_holder_must_be_another_verified_customer(self, customer, email):
        with pytest.raises(AccountRequestError, match="couldn't find"):
            request_account(customer, SAVINGS, co_holder_email=customer.email if email == "self" else email)

    def test_an_unverified_customer_cannot_be_invited(self, customer):
        with pytest.raises(AccountRequestError, match="couldn't find"):
            invite(customer, CustomerFactory(pending=True))

    def test_one_open_request_per_pair(self, customer, partner):
        invite(customer, partner)
        with pytest.raises(AccountRequestError, match="already have"):
            invite(customer, partner, CURRENT)

    def test_only_the_invited_customer_answers(self, customer, partner):
        request = invite(customer, partner)
        for someone in (customer, CustomerFactory()):
            with pytest.raises(AccountRequestError, match="not addressed to you"):
                respond_to_invitation(request, someone, accept=True)

    def test_a_declined_invitation_ends_the_request(self, customer, partner):
        request = respond_to_invitation(invite(customer, partner), partner, accept=False)
        assert request.status == AccountRequest.Status.DECLINED
        assert Notification.objects.filter(recipient=customer, title="Joint account invitation declined").exists()
        with pytest.raises(AccountRequestError):
            respond_to_invitation(request, partner, accept=True)

    def test_the_requester_cancels_while_it_is_open(self, customer, partner):
        request = invite(customer, partner)
        with pytest.raises(AccountRequestError, match="Only the customer who asked"):
            cancel_request(request, partner)
        assert cancel_request(request, customer).status == AccountRequest.Status.CANCELLED

    def test_the_bank_rejects_with_a_reason(self, customer, partner, staff):
        request = agreed(customer, partner)
        with pytest.raises(AccountRequestError, match="why"):
            reject_account_request(request, reviewer=staff, note="")
        request = reject_account_request(request, reviewer=staff, note="Relationship not confirmed.")
        assert request.status == AccountRequest.Status.REJECTED and not BankAccount.objects.filter(request=request)
        assert Notification.objects.filter(body="Relationship not confirmed.").count() == 2

    def test_staff_cannot_approve_a_joint_account_they_would_hold(self, partner):
        insider = CustomerFactory(is_staff=True)
        with pytest.raises(SelfApprovalError):
            approve_account_request(agreed(insider, partner), reviewer=insider)

    def test_a_block_after_agreeing_stops_the_opening(self, customer, partner, staff):
        request = agreed(customer, partner)
        User.objects.filter(pk=partner.pk).update(is_blocked=True)
        with pytest.raises(AccountRequestError, match="restricted"):
            approve_account_request(request, reviewer=staff)

    def test_joint_holders_both_see_and_use_the_account(self, client, customer, partner, staff):
        account = approve_account_request(agreed(customer, partner), reviewer=staff)
        client.force_login(partner)
        page = client.get(reverse("bank:accounts")).content.decode()
        assert account.number in page and escape(account.holder_names) in page


class TestAccountsPage:
    def test_invitations_are_answered_from_the_page(self, client, customer, partner):
        request = invite(customer, partner)
        client.force_login(partner)
        assert "invited you to a joint" in client.get(reverse("bank:accounts")).content.decode()
        client.post(reverse("bank:account-request-respond", args=[request.pk]), {"answer": "accept"})
        request.refresh_from_db()
        assert request.status == AccountRequest.Status.UNDER_REVIEW

    def test_a_joint_request_needs_the_co_holder_email(self, customer_client):
        response = customer_client.post(reverse("bank:accounts"), {"type": SAVINGS, "joint": "on"})
        assert response.status_code == 200 and response.context["form"].errors["co_holder_email"]

    def test_requests_are_cancelled_from_the_page(self, customer_client, customer, partner):
        request = invite(customer, partner)
        customer_client.post(reverse("bank:account-request-cancel", args=[request.pk]))
        request.refresh_from_db()
        assert request.status == AccountRequest.Status.CANCELLED

    def test_unverified_customers_are_asked_to_verify(self, client):
        client.force_login(CustomerFactory(unverified=True))
        page = client.get(reverse("bank:accounts")).content.decode()
        assert "opens once we've verified your identity" in page and 'name="type"' not in page

    def test_staff_open_joint_accounts_from_the_admin(self, staff_client, customer, partner):
        request = agreed(customer, partner)
        queue = staff_client.get(reverse("admin:bank_accountrequest_changelist"), {"status__exact": "review"})
        assert customer.username in queue.content.decode()
        assert staff_client.get(reverse("admin:bank_accountrequest_change", args=[request.pk])).status_code == 200
        staff_client.get(reverse("admin:bank_accountrequest_approve_request", args=[request.pk]))
        request.refresh_from_db()
        assert request.status == AccountRequest.Status.OPENED

    def test_a_frozen_account_still_shows_on_the_page(self, customer_client, customer):
        frozen = BankAccountFactory(holder=customer, status=BankAccount.Status.FROZEN, card=False)
        assert frozen.number in customer_client.get(reverse("bank:accounts")).content.decode()
