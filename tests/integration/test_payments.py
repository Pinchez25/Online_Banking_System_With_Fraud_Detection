from decimal import Decimal
from uuid import uuid4

import pytest
from django.urls import reverse

from bank.models import BankAccount, Card, Notification, Transaction
from bank.services.transactions import (
    AccountBlockedError,
    AccountNotOpenError,
    TransactionRequestError,
    request_transaction,
)
from events import topics
from events.models import OutboxEvent
from fraud.handlers import score_transaction
from fraud.models import RiskAssessment
from institution.services import format_money
from tests.factories import BankAccountFactory

pytestmark = pytest.mark.django_db
S, D = Transaction.Status, RiskAssessment.Decision


@pytest.fixture
def sender():
    return BankAccountFactory(balance="100000")


@pytest.fixture
def payee():
    return BankAccountFactory(balance="5000")


@pytest.fixture
def submit(django_capture_on_commit_callbacks, sender):
    """Request a transaction and run the after-commit pipeline: relay, scorer, decision."""
    def run(**kwargs):
        with django_capture_on_commit_callbacks(execute=True):
            txn = request_transaction(account=kwargs.pop("account", sender), **kwargs)
        txn.refresh_from_db()
        return txn
    return run


class TestRequestRules:
    def test_request_persists_a_screening_transaction_and_its_event_atomically(self, sender, payee):
        txn = request_transaction(account=sender, txn_type="T", amount="25", recipient=payee)
        event = OutboxEvent.objects.get()
        assert txn.status == S.SCREENING
        assert (event.topic, event.key) == (topics.TRANSACTION_REQUESTED, str(sender.pk))
        expected = {"transaction_id": str(txn.pk), "sender_balance": 100000.0, "recipient_balance": 5000.0}
        assert {key: event.payload[key] for key in expected} == expected
        assert BankAccount.objects.get(pk=sender.pk).balance == Decimal("100000")

    def test_limits_come_from_settings(self, settings, sender):
        settings.TRANSACTION_LIMITS = {"D": (100, 200), "W": (10, 10), "T": (10, 10)}
        for amount, bound in (("99", format_money(100, places=0)), ("201", format_money(200, places=0))):
            with pytest.raises(TransactionRequestError, match=bound):
                request_transaction(account=sender, txn_type="D", amount=amount)
        assert not OutboxEvent.objects.exists()

    def test_insufficient_funds_writes_nothing(self, sender):
        with pytest.raises(TransactionRequestError, match="Insufficient funds"):
            request_transaction(account=sender, txn_type="W", amount="100000.01")
        assert not Transaction.objects.exists() and not OutboxEvent.objects.exists()

    def test_a_frozen_account_cannot_be_used(self):
        with pytest.raises(AccountNotOpenError):
            request_transaction(account=BankAccountFactory(balance="500", status=BankAccount.Status.FROZEN),
                                txn_type="D", amount="50")

    @pytest.mark.parametrize("txn_type", ["W", "T"])
    def test_a_blocked_account_cannot_move_money_out(self, payee, txn_type):
        with pytest.raises(AccountBlockedError):
            request_transaction(account=BankAccountFactory(balance="500", holder__is_blocked=True),
                                txn_type=txn_type, amount="50", recipient=payee)

    def test_a_blocked_account_can_still_deposit(self):
        txn = request_transaction(account=BankAccountFactory(holder__is_blocked=True), txn_type="D", amount="50")
        assert txn.status == S.SCREENING

    def test_withdrawals_need_an_active_card(self, sender):
        sender.cards.update(status=Card.Status.FROZEN)
        with pytest.raises(TransactionRequestError, match="active debit card"):
            request_transaction(account=sender, txn_type="W", amount="100")

    @pytest.mark.parametrize("payee_kwargs", [{"status": BankAccount.Status.FROZEN}, {"holder__is_blocked": True}])
    def test_payments_only_go_to_open_unblocked_accounts(self, sender, payee_kwargs):
        with pytest.raises(TransactionRequestError, match="cannot receive"):
            request_transaction(account=sender, txn_type="T", amount="10", recipient=BankAccountFactory(**payee_kwargs))

    def test_customers_may_move_money_between_their_own_accounts(self, sender):
        savings = BankAccountFactory(holder=sender.primary_holder(), card=False)
        assert request_transaction(account=sender, txn_type="T", amount="10", recipient=savings).recipient == savings

    def test_self_transfer_is_a_recipient_error(self, sender):
        with pytest.raises(TransactionRequestError) as error:
            request_transaction(account=sender, txn_type="T", amount="25", recipient=sender)
        assert error.value.field == "recipient"

    def test_recipient_is_ignored_for_deposits(self, sender, payee):
        assert request_transaction(account=sender, txn_type="D", amount="50", recipient=payee).recipient is None


class TestScreeningPipeline:
    def test_low_risk_transfer_moves_to_pending_approval(self, submit, sender, payee):
        txn = submit(txn_type="T", amount="500", recipient=payee)
        assert (txn.status, txn.risk_assessment.decision) == (S.PENDING, D.ALLOW)
        assert not OutboxEvent.objects.filter(published_at__isnull=True).exists()
        assert Notification.objects.filter(recipient=sender.primary_holder(), title__contains="approval").exists()

    def test_deposits_are_never_blocked(self, submit):
        assert submit(txn_type="D", amount="900000").status == S.PENDING

    def test_rules_alone_escalate_a_mule_pass_through_to_review(self, submit, payee):
        submit(txn_type="D", amount="95000")
        txn = submit(txn_type="T", amount="99000", recipient=payee)
        assert {"pass_through", "account_drain"} <= {r["code"] for r in txn.risk_assessment.reasons}
        assert (txn.risk_assessment.decision, txn.status) == (D.REVIEW, S.PENDING)

    def test_velocity_burst_escalates_to_review(self, submit):
        for _ in range(5):
            submit(txn_type="W", amount="100")
        txn = submit(txn_type="W", amount="100")
        assert "velocity_burst" in {r["code"] for r in txn.risk_assessment.reasons}
        assert txn.risk_assessment.decision == D.REVIEW

    def test_a_confident_model_blocks_the_holder_and_alerts_the_fraud_team(self, settings, submit, sender, payee,
                                                                       active_model, mailoutbox):
        settings.FRAUD = {**settings.FRAUD, "ALERT_EMAIL": "fraud@example.com"}
        version = active_model(0.95)
        txn = submit(txn_type="T", amount="500", recipient=payee)
        holder = sender.primary_holder()
        assert (txn.risk_assessment.decision, txn.risk_assessment.model_version) == (D.BLOCK, version)
        assert (txn.status, holder.is_blocked) == (S.REJECTED, True)
        assert Notification.objects.filter(recipient=holder, level="danger").exists()
        [alert] = mailoutbox
        assert alert.to == ["fraud@example.com"] and txn.transaction_id in alert.subject

    def test_redelivered_events_are_idempotent(self, submit, payee, django_capture_on_commit_callbacks):
        txn = submit(txn_type="T", amount="500", recipient=payee)
        with django_capture_on_commit_callbacks(execute=True):
            score_transaction(OutboxEvent.objects.get(topic=topics.TRANSACTION_REQUESTED).payload)
        assert RiskAssessment.objects.filter(transaction=txn).count() == 1
        assert OutboxEvent.objects.filter(topic=topics.FRAUD_DECISION).count() == 1


    def test_a_redelivery_fills_in_a_profile_update_lost_after_scoring(self, submit, sender, profile_redis):
        submit(txn_type="W", amount="100")
        profile_redis.flushall()
        score_transaction(OutboxEvent.objects.get(topic=topics.TRANSACTION_REQUESTED).payload)
        assert profile_redis.hget(f"fp:{sender.pk}", "out_n") == "1"

class TestPaymentViews:
    def test_transfer_form_takes_an_account_number(self, client, sender, payee, django_capture_on_commit_callbacks):
        client.force_login(sender.primary_holder())
        with django_capture_on_commit_callbacks(execute=True):
            response = client.post(reverse("bank:send-money"), {"account": sender.pk, "amount": "25",
                                                                "recipient": payee.number, "request_key": uuid4()})
        assert response["Location"] == reverse("bank:dashboard")
        assert Transaction.objects.get(recipient=payee).status == S.PENDING

    def test_unknown_account_number_is_a_form_error(self, customer_client, account):
        response = customer_client.post(reverse("bank:send-money"), {"account": account.pk, "amount": "25",
                                                                     "recipient": "019999999999", "request_key": uuid4()})
        assert "No open account has this account number." in response.content.decode()
        assert not Transaction.objects.exists()

    @pytest.mark.parametrize(("name", "txn_type"), [("bank:deposit-money", "D"), ("bank:withdraw-money", "W")])
    def test_money_forms_create_screening_requests(self, customer_client, account, name, txn_type):
        response = customer_client.post(reverse(name), {"account": account.pk, "amount": "25", "request_key": uuid4()})
        assert response["Location"] == reverse("bank:dashboard")
        assert Transaction.objects.get(account=account, type=txn_type).status == S.SCREENING

    def test_money_forms_refuse_someone_elses_account(self, customer_client):
        other = BankAccountFactory(balance="500")
        response = customer_client.post(reverse("bank:withdraw-money"),
                                        {"account": other.pk, "amount": "25", "request_key": uuid4()})
        assert response.status_code == 200 and not Transaction.objects.exists()

    def test_blocked_customers_keep_read_only_access(self, client):
        account = BankAccountFactory(balance="500", holder__is_blocked=True)
        client.force_login(account.primary_holder())
        for name in ("bank:dashboard", "bank:transactions", "accounts:profile-detail"):
            response = client.get(reverse(name))
            assert response.status_code == 200 and "Your account is restricted." in response.content.decode(), name

        response = client.post(reverse("bank:withdraw-money"),
                               {"account": account.pk, "amount": "25", "request_key": uuid4()})
        assert response.status_code == 200 and "withdrawals and transfers are paused" in response.content.decode()
        assert "_auth_user_id" in client.session and not Transaction.objects.exists()
