from datetime import timedelta
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from bank.forms import AccountRequestForm, MandateForm
from bank.models import AccountHolder, BankAccount, Notification, Transaction
from bank.products import Mandate
from bank.services import joint_accounts
from bank.services.account_requests import approve_account_request, request_account, respond_to_invitation
from bank.services.joint_accounts import JointAccountError
from bank.services.transactions import TransactionRequestError, request_transaction
from events import topics
from events.models import OutboxEvent
from loans.models import Loan
from loans.services import (
    LoanError,
    apply_for_loan,
    cancel_loan_application,
    co_sign_loan,
    decline_loan,
    expire_unanswered_applications,
    loans_waiting_for,
)
from tests.factories import BankAccountFactory, CustomerFactory

pytestmark = pytest.mark.django_db
S = Transaction.Status


@pytest.fixture
def alice():
    return CustomerFactory(account=False, first_name="Alice")


@pytest.fixture
def bob():
    return CustomerFactory(account=False, first_name="Bob")


@pytest.fixture
def joint(alice, bob):
    """A joint account Alice and Bob hold; pass a mandate to sign it differently."""
    def make(mandate=Mandate.EITHER, sole_limit=None, balance="100000"):
        account = BankAccountFactory(holder=alice, balance=balance, mandate=mandate, sole_limit=sole_limit)
        AccountHolder.objects.create(account=account, customer=bob, role=AccountHolder.Role.JOINT)
        return account
    return make


@pytest.fixture
def payee():
    return BankAccountFactory(balance="0")


def pay(account, by, amount="5000", txn_type="T", recipient=None):
    return request_transaction(account=account, txn_type=txn_type, amount=amount, requested_by=by,
                               recipient=recipient if txn_type == "T" else None)


def screening_events():
    return OutboxEvent.objects.filter(topic=topics.TRANSACTION_REQUESTED).count()


def alerts_for(customer):
    return list(Notification.objects.filter(recipient=customer).values_list("title", flat=True))


class TestWhoSigns:
    def test_either_holder_pays_alone(self, joint, alice, payee):
        txn = pay(joint(), alice, recipient=payee)
        assert txn.status == S.SCREENING and txn.requested_by == alice
        assert screening_events() == 1

    def test_both_holders_must_sign_every_payment_out(self, joint, alice, bob, payee):
        account = joint(Mandate.BOTH)
        transfer, withdrawal = pay(account, alice, recipient=payee), pay(account, alice, txn_type="W")
        assert (transfer.status, withdrawal.status) == (S.AWAITING_CO_HOLDER, S.AWAITING_CO_HOLDER)
        assert screening_events() == 0
        assert alerts_for(bob).count("Payment waiting for your approval") == 2
        assert BankAccount.objects.get(pk=account.pk).balance == Decimal("100000")

    def test_deposits_never_need_a_second_signature(self, joint, alice):
        assert pay(joint(Mandate.BOTH), alice, txn_type="D").status == S.SCREENING

    @pytest.mark.parametrize(("amount", "status"), [("20000", S.SCREENING), ("20000.01", S.AWAITING_CO_HOLDER)])
    def test_up_to_the_limit_one_signs_above_it_both(self, joint, alice, payee, amount, status):
        account = joint(Mandate.LIMIT, sole_limit=Decimal("20000"))
        assert pay(account, alice, amount=amount, recipient=payee).status == status

    def test_a_mandate_on_a_one_holder_account_changes_nothing(self, alice, payee):
        account = BankAccountFactory(holder=alice, balance="1000", mandate=Mandate.BOTH)
        assert pay(account, alice, amount="100", recipient=payee).status == S.SCREENING

    def test_a_payment_needing_both_must_say_who_asked(self, joint, payee):
        with pytest.raises(TransactionRequestError, match="Both holders"):
            request_transaction(account=joint(Mandate.BOTH), txn_type="W", amount="100")
        assert not Transaction.objects.exists()


class TestCoSigning:
    def test_the_other_holder_approves_and_it_goes_to_screening(self, joint, alice, bob, payee):
        txn = joint_accounts.co_sign(pay(joint(Mandate.BOTH), alice, recipient=payee), bob)
        txn.refresh_from_db()
        assert (txn.status, txn.co_signed_by, txn.co_signed_at is not None) == (S.SCREENING, bob, True)
        event = OutboxEvent.objects.get(topic=topics.TRANSACTION_REQUESTED)
        assert event.payload["transaction_id"] == str(txn.pk)
        assert "Payment approved by your co-holder" in alerts_for(alice)

    def test_the_holder_who_asked_cannot_sign_twice(self, joint, alice, payee):
        txn = pay(joint(Mandate.BOTH), alice, recipient=payee)
        with pytest.raises(JointAccountError, match="other holder"):
            joint_accounts.co_sign(txn, alice)

    def test_someone_who_does_not_hold_the_account_cannot_sign(self, joint, alice, payee):
        txn = pay(joint(Mandate.BOTH), alice, recipient=payee)
        with pytest.raises(JointAccountError, match="other holder"):
            joint_accounts.co_sign(txn, CustomerFactory())
        assert Transaction.objects.get(pk=txn.pk).status == S.AWAITING_CO_HOLDER

    def test_signing_checks_the_balance_again(self, joint, alice, bob, payee):
        account = joint(Mandate.BOTH, balance="6000")
        txn = pay(account, alice, recipient=payee)
        BankAccount.objects.filter(pk=account.pk).update(balance=Decimal("1000"))
        with pytest.raises(TransactionRequestError, match="Insufficient funds"):
            joint_accounts.co_sign(txn, bob)
        assert Transaction.objects.get(pk=txn.pk).status == S.AWAITING_CO_HOLDER

    def test_signing_checks_the_recipient_can_still_be_paid(self, joint, alice, bob, payee):
        txn = pay(joint(Mandate.BOTH), alice, recipient=payee)
        BankAccount.objects.filter(pk=payee.pk).update(status=BankAccount.Status.CLOSED)
        with pytest.raises(TransactionRequestError, match="cannot receive"):
            joint_accounts.co_sign(txn, bob)

    def test_the_other_holder_can_decline(self, joint, alice, bob, payee):
        txn = joint_accounts.decline(pay(joint(Mandate.BOTH), alice, recipient=payee), bob)
        assert txn.status == S.REJECTED and screening_events() == 0
        assert "Payment declined by your co-holder" in alerts_for(alice)
        with pytest.raises(JointAccountError, match="moved on"):
            joint_accounts.co_sign(txn, bob)

    def test_only_the_holder_who_asked_can_cancel(self, joint, alice, bob, payee):
        txn = pay(joint(Mandate.BOTH), alice, recipient=payee)
        with pytest.raises(JointAccountError, match="who asked"):
            joint_accounts.cancel(txn, bob)
        assert joint_accounts.cancel(txn, alice).status == S.CANCELLED
        assert "Payment cancelled" in alerts_for(bob)

    def test_each_holder_sees_their_side_of_waiting_payments(self, joint, alice, bob, payee):
        txn = pay(joint(Mandate.BOTH), alice, recipient=payee)
        assert list(joint_accounts.waiting_for(bob)) == [txn] and not joint_accounts.waiting_for(alice).exists()
        assert list(joint_accounts.waiting_on_others(alice)) == [txn]
        assert not joint_accounts.waiting_on_others(bob).exists()


class TestLoans:
    @pytest.fixture(autouse=True)
    def loan_terms(self, settings):
        settings.LOANS = {"ANNUAL_RATE": "0.12", "TERMS_MONTHS": (6, 12), "MIN_AMOUNT": 1_000, "MAX_AMOUNT": 100_000}

    @staticmethod
    def apply(account, by, principal="12000"):
        return apply_for_loan(account=account, principal=principal, term_months=12, purpose="Roof", applied_by=by)

    def test_a_loan_on_a_joint_account_waits_for_the_other_holder(self, joint, alice, bob):
        loan = self.apply(joint(), alice)
        assert (loan.status, loan.applied_by) == (Loan.Status.AWAITING_CO_HOLDER, alice)
        assert "Loan application waiting for you" in alerts_for(bob)
        assert list(loans_waiting_for(bob)) == [loan] and not loans_waiting_for(alice).exists()

    def test_it_waits_whatever_the_mandate_since_both_would_owe_it(self, joint, alice):
        assert self.apply(joint(Mandate.EITHER), alice).status == Loan.Status.AWAITING_CO_HOLDER

    def test_a_one_holder_account_goes_straight_to_the_bank(self, alice):
        loan = self.apply(BankAccountFactory(holder=alice), alice)
        assert loan.status == Loan.Status.APPLIED

    def test_agreeing_sends_it_to_the_bank(self, joint, alice, bob):
        loan = co_sign_loan(self.apply(joint(), alice), bob)
        loan.refresh_from_db()
        assert (loan.status, loan.co_signed_by) == (Loan.Status.APPLIED, bob)
        assert "Loan application agreed" in alerts_for(alice)

    def test_the_applicant_cannot_agree_for_the_other_holder(self, joint, alice):
        with pytest.raises(LoanError, match="other holder"):
            co_sign_loan(self.apply(joint(), alice), alice)

    def test_declining_or_cancelling_ends_it_and_frees_the_account(self, joint, alice, bob):
        account = joint()
        assert decline_loan(self.apply(account, alice), bob).status == Loan.Status.REJECTED
        loan = self.apply(account, alice)
        with pytest.raises(LoanError, match="who applied"):
            cancel_loan_application(loan, bob)
        assert cancel_loan_application(loan, alice).status == Loan.Status.CANCELLED
        assert self.apply(account, bob).status == Loan.Status.AWAITING_CO_HOLDER

    def test_one_application_at_a_time_counts_the_waiting_one(self, joint, alice, bob):
        account = joint()
        self.apply(account, alice)
        with pytest.raises(LoanError, match="already have a loan"):
            self.apply(account, bob)

    def test_a_loan_needs_to_know_who_applied_on_a_joint_account(self, joint):
        with pytest.raises(LoanError, match="Both holders"):
            apply_for_loan(account=joint(), principal="12000", term_months=12, purpose="Roof")

    def test_the_other_holder_agrees_from_the_loans_page(self, client, joint, alice, bob):
        loan = self.apply(joint(), alice)
        client.force_login(bob)
        assert "Loan applications waiting for you" in client.get(reverse("loans:index")).content.decode()
        client.post(reverse("loans:answer", args=[loan.pk]), {"answer": "agree"})
        assert Loan.objects.get(pk=loan.pk).status == Loan.Status.APPLIED


class TestLapsing:
    def test_payments_left_unanswered_lapse(self, settings, joint, alice, bob, payee):
        settings.JOINT_ACCOUNTS = {"CO_SIGN_HOURS": 72}
        account = joint(Mandate.BOTH)
        old, fresh = pay(account, alice, recipient=payee), pay(account, alice, txn_type="W")
        Transaction.objects.filter(pk=old.pk).update(date=timezone.now() - timedelta(hours=73))
        assert joint_accounts.expire_unanswered() == 1
        assert Transaction.objects.get(pk=old.pk).status == S.CANCELLED
        assert Transaction.objects.get(pk=fresh.pk).status == S.AWAITING_CO_HOLDER
        assert "Payment lapsed" in alerts_for(alice) and "Payment lapsed" in alerts_for(bob)

    def test_loan_applications_left_unanswered_lapse(self, settings, joint, alice):
        settings.JOINT_ACCOUNTS = {"CO_SIGN_HOURS": 72}
        settings.LOANS = {"ANNUAL_RATE": "0.12", "TERMS_MONTHS": (12,), "MIN_AMOUNT": 1_000, "MAX_AMOUNT": 100_000}
        loan = apply_for_loan(account=joint(), principal="5000", term_months=12, purpose="Roof", applied_by=alice)
        Loan.objects.filter(pk=loan.pk).update(applied_at=timezone.now() - timedelta(hours=80))
        assert expire_unanswered_applications() == 1
        assert Loan.objects.get(pk=loan.pk).status == Loan.Status.CANCELLED


class TestChangingTheMandate:
    def test_a_stricter_mandate_applies_at_once(self, joint, alice, bob):
        account = joint()
        assert joint_accounts.change_mandate(account, alice, mandate=Mandate.LIMIT, sole_limit="5000") is True
        account.refresh_from_db()
        assert (account.mandate, account.sole_limit, account.proposed_mandate) == (Mandate.LIMIT, Decimal("5000"), "")
        assert "Signing mandate changed" in alerts_for(bob)

    def test_a_looser_mandate_waits_for_the_other_holder(self, joint, alice, bob):
        account = joint(Mandate.BOTH)
        assert joint_accounts.change_mandate(account, alice, mandate=Mandate.EITHER) is False
        account.refresh_from_db()
        assert (account.mandate, account.proposed_mandate, account.mandate_proposed_by) == (
            Mandate.BOTH, Mandate.EITHER, alice)
        with pytest.raises(JointAccountError, match="other holder must agree"):
            joint_accounts.answer_mandate_change(account, alice, accept=True)
        joint_accounts.answer_mandate_change(account, bob, accept=True)
        account.refresh_from_db()
        assert (account.mandate, account.proposed_mandate) == (Mandate.EITHER, "")

    def test_raising_the_limit_is_looser(self, joint, alice):
        account = joint(Mandate.LIMIT, sole_limit=Decimal("5000"))
        assert joint_accounts.change_mandate(account, alice, mandate=Mandate.LIMIT, sole_limit="9000") is False
        assert joint_accounts.change_mandate(account, alice, mandate=Mandate.LIMIT, sole_limit="1000") is True

    @pytest.mark.parametrize("by", ["alice", "bob"])
    def test_a_proposal_can_be_withdrawn_or_declined(self, joint, alice, bob, by):
        account = joint(Mandate.BOTH)
        joint_accounts.change_mandate(account, alice, mandate=Mandate.EITHER)
        joint_accounts.answer_mandate_change(account, {"alice": alice, "bob": bob}[by], accept=False)
        account.refresh_from_db()
        assert (account.mandate, account.proposed_mandate) == (Mandate.BOTH, "")

    def test_only_joint_accounts_have_a_mandate(self, alice):
        with pytest.raises(JointAccountError, match="Only joint accounts"):
            joint_accounts.change_mandate(BankAccountFactory(holder=alice), alice, mandate=Mandate.BOTH)

    def test_a_limit_mandate_needs_a_limit(self, joint, alice):
        with pytest.raises(JointAccountError, match="most either of you"):
            joint_accounts.change_mandate(joint(), alice, mandate=Mandate.LIMIT)

    def test_a_joint_account_opens_with_the_mandate_both_agreed_to(self, alice, bob, staff):
        request = request_account(alice, BankAccount.Type.SAVINGS, co_holder_email=bob.email,
                                  mandate=Mandate.LIMIT, sole_limit=Decimal("7500"))
        assert "Either of you up to" in Notification.objects.get(recipient=bob).body
        account = approve_account_request(respond_to_invitation(request, bob, accept=True), reviewer=staff)
        assert (account.mandate, account.sole_limit) == (Mandate.LIMIT, Decimal("7500"))


class TestForms:
    def test_a_limit_mandate_needs_its_limit(self):
        form = MandateForm({"mandate": Mandate.LIMIT})
        assert not form.is_valid() and "sole_limit" in form.errors
        assert MandateForm({"mandate": Mandate.BOTH, "sole_limit": "50"}).is_valid()

    def test_a_personal_account_ignores_the_mandate(self):
        form = AccountRequestForm({"type": BankAccount.Type.SAVINGS, "mandate": Mandate.LIMIT})
        assert form.is_valid(), form.errors
        assert (form.cleaned_data["mandate"], form.cleaned_data["sole_limit"]) == (Mandate.EITHER, None)


class TestPages:
    def test_the_other_holder_approves_from_the_accounts_page(self, client, joint, alice, bob, payee):
        txn = pay(joint(Mandate.BOTH), alice, recipient=payee)
        client.force_login(bob)
        assert txn.transaction_id in client.get(reverse("bank:accounts")).content.decode()
        response = client.post(reverse("bank:transaction-co-sign", args=[txn.pk]), {"answer": "approve"})
        assert response.status_code == 302
        assert Transaction.objects.get(pk=txn.pk).status == S.SCREENING

    def test_sending_money_says_when_the_co_holder_must_approve(self, client, joint, alice, payee):
        account = joint(Mandate.BOTH)
        client.force_login(alice)
        response = client.post(reverse("bank:withdraw-money"), {"account": account.pk, "amount": "100",
                                                                 "request_key": "8b5a4f1e-0c9d-4b7a-9f1e-2a3b4c5d6e7f"},
                                follow=True)
        assert "needs the account&#x27;s other holder to approve it" in response.content.decode()
        assert Transaction.objects.get().status == S.AWAITING_CO_HOLDER

    def test_changing_the_mandate_from_the_accounts_page(self, client, joint, alice):
        account = joint()
        client.force_login(alice)
        client.post(reverse("bank:account-mandate", args=[account.pk]), {"mandate": Mandate.BOTH})
        assert BankAccount.objects.get(pk=account.pk).mandate == Mandate.BOTH

    def test_a_stranger_cannot_change_someone_elses_mandate(self, client, joint):
        account = joint()
        client.force_login(CustomerFactory())
        response = client.post(reverse("bank:account-mandate", args=[account.pk]), {"mandate": Mandate.BOTH})
        assert response.status_code == 404
        assert BankAccount.objects.get(pk=account.pk).mandate == Mandate.EITHER
