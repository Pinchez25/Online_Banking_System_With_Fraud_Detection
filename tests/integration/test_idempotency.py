import threading
from decimal import Decimal
from uuid import uuid4

import pytest
from django.db import IntegrityError, connection, transaction

from accounts.models import Account
from bank.ledger import TransactionType as T
from bank.models import Transaction
from bank.services.transactions import TransactionRequestError, request_transaction
from events import topics
from events.models import OutboxEvent
from loans.models import Loan
from loans.services import LoanError, apply_for_loan, approve_loan, repay_loan
from tests.factories import AccountFactory, TransactionFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def sender():
    return AccountFactory(bank_balances="1000")


@pytest.fixture
def payee():
    return AccountFactory()


@pytest.fixture
def loan(staff):
    borrower = AccountFactory(bank_balances="5000")
    return approve_loan(apply_for_loan(account=borrower, principal=Decimal("6000"), term_months=12, purpose="Stock"),
                        reviewer=staff)


class TestRepeatedRequests:
    @pytest.mark.parametrize("txn_type", [T.DEPOSIT, T.WITHDRAWAL, T.TRANSFER])
    def test_the_same_request_twice_creates_one_transaction(self, sender, payee, txn_type):
        key = uuid4()
        request = {"account": sender, "txn_type": txn_type, "amount": Decimal("50"), "request_key": key,
                   "recipient": payee if txn_type == T.TRANSFER else None}
        first, second = request_transaction(**request), request_transaction(**request)
        assert first.pk == second.pk
        assert Transaction.objects.filter(account=sender).count() == 1
        assert OutboxEvent.objects.filter(topic=topics.TRANSACTION_REQUESTED).count() == 1

    def test_a_repeat_is_recognised_even_after_the_account_changed(self, sender):
        key = uuid4()
        first = request_transaction(account=sender, txn_type=T.WITHDRAWAL, amount=Decimal("50"), request_key=key)
        Account.objects.filter(pk=sender.pk).update(is_blocked=True)
        assert request_transaction(account=sender, txn_type=T.WITHDRAWAL, amount=Decimal("50.00"),
                                   request_key=key).pk == first.pk

    @pytest.mark.parametrize("change", [{"amount": Decimal("60")}, {"txn_type": T.WITHDRAWAL}])
    def test_a_key_cannot_be_reused_for_a_different_request(self, sender, change):
        request = {"account": sender, "txn_type": T.DEPOSIT, "amount": Decimal("50"), "request_key": uuid4()}
        request_transaction(**request)
        with pytest.raises(TransactionRequestError, match="different request"):
            request_transaction(**{**request, **change})
        assert Transaction.objects.filter(account=sender).count() == 1

    def test_different_keys_are_different_requests(self, sender):
        for _ in range(2):
            request_transaction(account=sender, txn_type=T.DEPOSIT, amount=Decimal("50"), request_key=uuid4())
        assert Transaction.objects.filter(account=sender).count() == 2

    def test_keys_belong_to_one_account(self, sender, payee):
        key = uuid4()
        request_transaction(account=sender, txn_type=T.DEPOSIT, amount=Decimal("50"), request_key=key)
        request_transaction(account=payee, txn_type=T.DEPOSIT, amount=Decimal("50"), request_key=key)
        assert Transaction.objects.filter(request_key=key).count() == 2

    def test_the_database_refuses_a_duplicate_key(self, sender):
        key = uuid4()
        TransactionFactory(account=sender, request_key=key)
        with pytest.raises(IntegrityError), transaction.atomic():
            TransactionFactory(account=sender, request_key=key)


class TestRepeatedRepayments:
    def test_the_same_repayment_twice_is_taken_once(self, loan):
        key = uuid4()
        for _ in range(2):
            repaid = repay_loan(account=loan.account, loan_id=loan.pk, amount=Decimal("100"), request_key=key)
        assert repaid.amount_repaid == Decimal("100")
        assert Account.objects.get(pk=loan.account_id).bank_balances == Decimal("10900")
        assert loan.repayments.count() == 1

    def test_a_key_cannot_be_reused_for_a_different_repayment(self, loan):
        key = uuid4()
        repay_loan(account=loan.account, loan_id=loan.pk, amount=Decimal("100"), request_key=key)
        with pytest.raises(LoanError, match="different request"):
            repay_loan(account=loan.account, loan_id=loan.pk, amount=Decimal("200"), request_key=key)
        assert Loan.objects.get(pk=loan.pk).amount_repaid == Decimal("100")


@pytest.mark.django_db(transaction=True)
def test_simultaneous_duplicates_create_one_transaction():
    sender, key = AccountFactory(bank_balances="1000"), uuid4()
    results, start = [], threading.Barrier(4)

    def submit():
        try:
            start.wait()
            results.append(request_transaction(account=sender, txn_type=T.DEPOSIT, amount=Decimal("50"),
                                               request_key=key).pk)
        finally:
            connection.close()

    threads = [threading.Thread(target=submit) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(results) == 4 and len(set(results)) == 1
    assert Transaction.objects.filter(account=sender).count() == 1
