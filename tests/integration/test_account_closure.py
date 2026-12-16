from decimal import Decimal

import pytest
from django.urls import reverse

from bank.models import AccountHolder, BankAccount, Card, Notification, ReversalRequest
from bank.services.account_closure import AccountClosureError, answer_closure, request_closure
from bank.services.transactions import request_transaction
from loans.models import Loan
from tests.factories import BankAccountFactory, CustomerFactory, TransactionFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def alice():
    return CustomerFactory(account=False, first_name="Alice")


@pytest.fixture
def bob():
    return CustomerFactory(account=False, first_name="Bob")


@pytest.fixture
def joint(alice, bob):
    account = BankAccountFactory(holder=alice)
    AccountHolder.objects.create(account=account, customer=bob, role=AccountHolder.Role.JOINT)
    return account


def status(account):
    return BankAccount.objects.get(pk=account.pk).status


def test_an_empty_account_of_ones_own_closes_at_once_and_its_cards_go(alice):
    account = BankAccountFactory(holder=alice)
    assert request_closure(account, alice) is True
    assert status(account) == BankAccount.Status.CLOSED
    assert not account.cards.filter(status__in=Card.LIVE_STATUSES).exists()


@pytest.mark.parametrize("blocker", ["balance", "loan", "payment", "reversal"])
def test_an_account_with_anything_open_stays_open(alice, blocker):
    account = BankAccountFactory(holder=alice, balance="0")
    if blocker == "balance":
        BankAccount.objects.filter(pk=account.pk).update(balance=Decimal("1"))
    elif blocker == "loan":
        Loan.objects.create(account=account, principal=1000, term_months=6, annual_rate="0.1", monthly_instalment=200,
                            total_repayable=1200, purpose="x")
    elif blocker == "payment":
        request_transaction(account=account, txn_type="D", amount="50", requested_by=alice)
    else:
        original = TransactionFactory(account=account, type="D", amount="10", status="approved")
        ReversalRequest.objects.create(original=original, status=ReversalRequest.Status.UNDER_REVIEW,
                                       reason=ReversalRequest.Reason.OTHER, details="x", requested_by=alice,
                                       reference="REV0000001")
    with pytest.raises(AccountClosureError):
        request_closure(BankAccount.objects.get(pk=account.pk), alice)
    assert status(account) == BankAccount.Status.ACTIVE


def test_a_joint_account_closes_only_when_the_other_holder_agrees(joint, alice, bob):
    assert request_closure(joint, alice) is False
    assert status(joint) == BankAccount.Status.ACTIVE
    assert Notification.objects.filter(recipient=bob, title="Account closure waiting for you").exists()
    with pytest.raises(AccountClosureError, match="other holder must agree"):
        answer_closure(joint, alice, accept=True)
    answer_closure(joint, bob, accept=True)
    assert status(joint) == BankAccount.Status.CLOSED


@pytest.mark.parametrize("by", ["alice", "bob"])
def test_a_closure_request_can_be_withdrawn_or_declined(joint, alice, bob, by):
    request_closure(joint, alice)
    answer_closure(joint, {"alice": alice, "bob": bob}[by], accept=False)
    account = BankAccount.objects.get(pk=joint.pk)
    assert (account.status, account.closure_requested_by) == (BankAccount.Status.ACTIVE, None)


def test_agreeing_checks_again_that_nothing_is_open(joint, alice, bob):
    request_closure(joint, alice)
    BankAccount.objects.filter(pk=joint.pk).update(balance=Decimal("10"))
    with pytest.raises(AccountClosureError, match="balance must be zero"):
        answer_closure(joint, bob, accept=True)
    assert status(joint) == BankAccount.Status.ACTIVE


def test_only_a_holder_can_close_it(client, alice):
    account = BankAccountFactory(holder=alice)
    with pytest.raises(AccountClosureError, match="not your account"):
        request_closure(account, CustomerFactory())
    client.force_login(CustomerFactory())
    assert client.post(reverse("bank:account-close", args=[account.pk])).status_code == 404


def test_closing_from_the_accounts_page(client, alice):
    account = BankAccountFactory(holder=alice)
    client.force_login(alice)
    response = client.post(reverse("bank:account-close", args=[account.pk]), follow=True)
    assert f"Account {account.number} is closed." in response.content.decode()
    assert status(account) == BankAccount.Status.CLOSED
