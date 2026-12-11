
import pytest
from django.db import IntegrityError, transaction
from django.db.models import ProtectedError
from django.urls import reverse

from bank.ledger import TransactionType as T
from bank.models import Transaction
from bank.services.approval import approve_transaction
from tests.factories import BankAccountFactory, RiskAssessmentFactory, TransactionFactory

pytestmark = pytest.mark.django_db
S = Transaction.Status


@pytest.fixture
def sender():
    return BankAccountFactory(balance="1000")


@pytest.fixture
def payee():
    return BankAccountFactory(balance="500")


@pytest.fixture
def approved(staff, sender, payee):
    def post(txn_type, amount="300"):
        txn = TransactionFactory(account=sender, type=txn_type, amount=amount,
                                 recipient=payee if txn_type == T.TRANSFER else None)
        return approve_transaction(txn, approved_by=staff)
    return post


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
