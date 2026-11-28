from decimal import Decimal

import pytest
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.db.models import ProtectedError
from django.urls import reverse

from accounts.policies import SelfApprovalError
from bank.ledger import TransactionType as T
from bank.models import Notification, Transaction
from bank.services.approval import approve_transaction
from bank.services.history import to_row, transactions_for
from bank.services.reversals import ReversalError, reverse_transaction
from tests.factories import AccountFactory, RiskAssessmentFactory, TransactionFactory

pytestmark = pytest.mark.django_db
S = Transaction.Status


@pytest.fixture
def sender():
    return AccountFactory(bank_balances="1000")


@pytest.fixture
def payee():
    return AccountFactory(bank_balances="500")


@pytest.fixture
def approved(staff, sender, payee):
    def post(txn_type, amount="300"):
        txn = TransactionFactory(account=sender, type=txn_type, amount=amount,
                                 recipient=payee if txn_type == T.TRANSFER else None)
        return approve_transaction(txn, approved_by=staff)
    return post


def balances(*accounts):
    return [type(a).objects.get(pk=a.pk).bank_balances for a in accounts]


class TestReversal:
    @pytest.mark.parametrize(("txn_type", "reversal_type", "expected"), [
        (T.DEPOSIT, T.WITHDRAWAL, ["1000", "500"]),
        (T.WITHDRAWAL, T.DEPOSIT, ["1000", "500"]),
        (T.TRANSFER, T.TRANSFER, ["1000", "500"]),
    ])
    def test_a_reversal_restores_balances_and_links_to_the_original(self, approved, staff, sender, payee,
                                                                    txn_type, reversal_type, expected):
        original = approved(txn_type)
        reversal = reverse_transaction(original, reversed_by=staff, reason="Posted twice")
        assert balances(sender, payee) == [Decimal(b) for b in expected]
        assert (reversal.type, reversal.status, reversal.approved_by) == (reversal_type, S.APPROVED, staff)
        assert (reversal.reverses, reversal.reversal_reason) == (original, "Posted twice")
        assert Transaction.objects.get(pk=original.pk).status == S.APPROVED
        assert Notification.objects.filter(recipient=sender, title__endswith="reversed").exists()

    def test_a_transfer_is_sent_back_from_the_recipient(self, approved, staff, sender, payee):
        reversal = reverse_transaction(approved(T.TRANSFER), reversed_by=staff, reason="Wrong payee")
        assert (reversal.account_id, reversal.recipient_id) == (payee.pk, sender.pk)

    def test_customers_see_what_was_reversed(self, approved, staff, sender):
        original = approved(T.DEPOSIT)
        reverse_transaction(original, reversed_by=staff, reason="Cheque bounced")
        descriptions = [to_row(t, sender.pk).description for t in transactions_for(sender.pk)]
        assert f"Reversal of {original.transaction_id}" in descriptions

    def test_money_already_spent_cannot_be_taken_back(self, approved, staff, sender, payee):
        original = approved(T.TRANSFER, amount="300")
        type(payee).objects.filter(pk=payee.pk).update(bank_balances=100)
        with pytest.raises(ReversalError, match="not enough"):
            reverse_transaction(original, reversed_by=staff, reason="Wrong payee")
        assert balances(sender, payee) == [Decimal("700"), Decimal("100")]
        assert not Transaction.objects.filter(reverses=original).exists()

    @pytest.mark.parametrize(("setup", "message"), [
        (lambda txn, staff: Transaction.objects.filter(pk=txn.pk).update(status=S.PENDING), "Only approved"),
        (lambda txn, staff: reverse_transaction(txn, reversed_by=staff, reason="once"), "already been reversed"),
    ])
    def test_only_an_unreversed_approved_transaction_can_be_reversed(self, approved, staff, setup, message):
        original = approved(T.DEPOSIT)
        setup(original, staff)
        with pytest.raises(ReversalError, match=message):
            reverse_transaction(original, reversed_by=staff, reason="again")

    def test_a_reversal_cannot_be_reversed(self, approved, staff):
        reversal = reverse_transaction(approved(T.DEPOSIT), reversed_by=staff, reason="Posted twice")
        with pytest.raises(ReversalError, match="cannot itself"):
            reverse_transaction(reversal, reversed_by=staff, reason="undo")

    def test_loan_postings_are_not_reversed_here(self, staff, sender):
        disbursement = TransactionFactory(account=sender, type=T.LOAN_DISBURSEMENT, status=S.APPROVED)
        with pytest.raises(ReversalError, match="from its loan"):
            reverse_transaction(disbursement, reversed_by=staff, reason="error")

    def test_a_reason_is_required(self, approved, staff):
        with pytest.raises(ReversalError, match="reason"):
            reverse_transaction(approved(T.DEPOSIT), reversed_by=staff, reason="  ")

    def test_staff_cannot_reverse_their_own_or_without_permission(self, staff):
        own = approve_transaction(TransactionFactory(account=staff), approved_by=AccountFactory(staff=True))
        with pytest.raises(SelfApprovalError):
            reverse_transaction(own, reversed_by=staff, reason="mine")
        with pytest.raises(PermissionDenied):
            reverse_transaction(own, reversed_by=AccountFactory(), reason="not staff")

    def test_the_database_requires_a_reason_on_a_reversal(self, approved):
        with pytest.raises(IntegrityError), transaction.atomic():
            TransactionFactory(type=T.WITHDRAWAL, status=S.APPROVED, reverses=approved(T.DEPOSIT))


class TestNothingIsDeleted:
    def test_the_database_refuses_to_delete_transactions_and_assessments(self):
        assessment = RiskAssessmentFactory()
        for rows in (Transaction.objects.filter(pk=TransactionFactory().pk), type(assessment).objects.all()):
            with pytest.raises(IntegrityError, match="cannot be deleted"), transaction.atomic():
                rows.delete()

    @pytest.mark.parametrize("party", ["account", "recipient", "approved_by"])
    def test_accounts_with_ledger_history_cannot_be_deleted(self, staff, sender, payee, party):
        txn = approve_transaction(TransactionFactory(account=sender, recipient=payee, type=T.TRANSFER), approved_by=staff)
        with pytest.raises(ProtectedError):
            getattr(txn, party).delete()

    def test_the_database_requires_a_recipient_on_every_transfer(self, sender):
        with pytest.raises(IntegrityError), transaction.atomic():
            Transaction.objects.create(account=sender, type=T.TRANSFER, amount=10)


class TestAdmin:
    def test_ledger_records_offer_no_delete(self, staff_client, approved):
        txn = approved(T.DEPOSIT)
        assessment = RiskAssessmentFactory()
        for url in (reverse("admin:bank_transaction_delete", args=[txn.pk]),
                    reverse("admin:fraud_riskassessment_delete", args=[assessment.pk])):
            assert staff_client.get(url).status_code == 403
        actions = staff_client.get(reverse("admin:bank_transaction_changelist")).context["action_form"]
        assert "delete_selected" not in dict(actions.fields["action"].choices)

    def test_a_pending_instruction_can_be_decided_but_not_edited(self, staff_client, sender):
        response = staff_client.get(reverse("admin:bank_transaction_change", args=[TransactionFactory(account=sender).pk]))
        readonly = set(response.context["adminform"].readonly_fields)
        assert {"account", "amount", "type", "recipient"} <= readonly and "status" not in readonly

    def test_reversing_from_the_dialog(self, staff_client, approved, sender):
        original = approved(T.DEPOSIT)
        url = reverse("admin:bank_transaction_reverse_row", args=[original.pk])
        assert "Reverse this transaction" in staff_client.get(url).content.decode()

        response = staff_client.post(url, {"reason": "Posted twice", "_form_submitted": "on"},
                                     headers={"HX-Request": "true"})
        assert response["HX-Redirect"] == reverse("admin:bank_transaction_change", args=[original.pk])
        assert balances(sender) == [Decimal("1000")]
        changelist = staff_client.get(reverse("admin:bank_transaction_changelist")).content.decode()
        assert "Reversed" in changelist

    def test_a_refused_reversal_is_explained(self, staff_client, sender):
        pending = TransactionFactory(account=sender)
        response = staff_client.post(reverse("admin:bank_transaction_reverse_row", args=[pending.pk]),
                                     {"reason": "x", "_form_submitted": "on"}, follow=True)
        assert any("Only approved" in str(m) for m in response.context["messages"])
