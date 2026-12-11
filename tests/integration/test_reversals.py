from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone

from accounts.policies import SelfApprovalError
from bank.admin import BankAccountForm
from bank.ledger import TransactionType as T
from bank.models import BankAccount, Notification, ReversalRequest, Transaction
from bank.services.approval import approve_transaction
from bank.services.history import to_row, transactions_for
from bank.services.reversals import (
    ReversalError,
    cancel,
    decide,
    escalate_unanswered,
    request_reversal,
    respond,
)
from bank.services.transactions import TransactionRequestError, request_transaction
from bank.tasks import escalate_unanswered_reversals
from tests.factories import BankAccountFactory, CustomerFactory, TransactionFactory

pytestmark = pytest.mark.django_db
S, RS, R = Transaction.Status, ReversalRequest.Status, ReversalRequest.Reason


@pytest.fixture
def sender():
    return BankAccountFactory(balance="1000")


@pytest.fixture
def payee():
    return BankAccountFactory(balance="500")


@pytest.fixture
def reviewer():
    return CustomerFactory(staff=True)


@pytest.fixture
def approved(staff, sender, payee):
    def post(txn_type=T.TRANSFER, amount="300"):
        txn = TransactionFactory(account=sender, type=txn_type, amount=amount,
                                 recipient=payee if txn_type == T.TRANSFER else None)
        return approve_transaction(txn, approved_by=staff)
    return post


@pytest.fixture
def asked(approved, sender):
    def ask(reason=R.WRONG_RECIPIENT, details="Typed the wrong account number", **kwargs):
        return request_reversal(approved(**kwargs), requested_by=sender.primary_holder(), reason=reason, details=details)
    return ask


def state(*accounts):
    fresh = BankAccount.objects.in_bulk([a.pk for a in accounts])
    return [(fresh[a.pk].balance, fresh[a.pk].held_balance) for a in accounts]


def money(*pairs):
    return [(Decimal(b), Decimal(h)) for b, h in pairs]


def disputed(case, payee):
    return respond(case, responder=payee.primary_holder(), agree=False, note="It was payment for goods delivered")


class TestRequesting:
    def test_asking_holds_the_money_on_the_recipient_and_asks_them_first(self, asked, sender, payee):
        case = asked()
        assert case.status == RS.AWAITING_RECIPIENT
        assert (case.held_account_id, case.held_amount) == (payee.pk, Decimal("300"))
        assert state(sender, payee) == money(("700", "0"), ("800", "300"))
        assert timedelta(hours=47) < case.respond_by - timezone.now() <= timedelta(hours=48)
        assert Notification.objects.filter(recipient=payee.primary_holder(), title__startswith="Please respond").exists()

    def test_held_money_cannot_be_spent(self, asked, payee):
        asked()
        with pytest.raises(TransactionRequestError, match="on hold"):
            request_transaction(account=payee, txn_type=T.WITHDRAWAL, amount=Decimal("600"))
        request_transaction(account=payee, txn_type=T.WITHDRAWAL, amount=Decimal("500"))

    def test_a_payment_requested_before_the_hold_cannot_be_approved_into_it(self, asked, staff, payee):
        withdrawal = TransactionFactory(account=payee, type=T.WITHDRAWAL, amount="600")
        asked()
        with pytest.raises(ValueError, match="enough funds"):
            approve_transaction(withdrawal, approved_by=staff)
        assert state(payee) == money(("800", "300"))

    def test_the_database_refuses_to_spend_held_money(self, asked, payee):
        asked()
        with pytest.raises(IntegrityError), transaction.atomic():
            BankAccount.objects.filter(pk=payee.pk).update(balance=Decimal("299"))

    def test_only_what_is_left_is_held_when_the_money_was_already_spent(self, approved, sender, payee):
        original = approved()
        BankAccount.objects.filter(pk=payee.pk).update(balance=Decimal("120"))
        case = request_reversal(original, requested_by=sender.primary_holder(), reason=R.WRONG_AMOUNT, details="Meant 30")
        assert case.held_amount == Decimal("120")

    def test_customers_need_an_account_in_good_standing(self, approved, sender):
        original = approved()
        BankAccount.objects.filter(pk=sender.pk).update(status=BankAccount.Status.FROZEN)
        with pytest.raises(ReversalError, match="good standing"):
            request_reversal(original, requested_by=sender.primary_holder(), reason=R.DUPLICATE, details="Paid twice")

    def test_customers_must_ask_within_the_window(self, settings, approved, sender):
        original = approved()
        Transaction.objects.filter(pk=original.pk).update(approved_at=timezone.now() - timedelta(days=15))
        with pytest.raises(ReversalError, match="within 14 days"):
            request_reversal(original, requested_by=sender.primary_holder(), reason=R.DUPLICATE, details="Paid twice")

    def test_staff_have_a_longer_window_for_bank_errors(self, approved, sender, reviewer):
        deposit = approved(T.DEPOSIT)
        Transaction.objects.filter(pk=deposit.pk).update(approved_at=timezone.now() - timedelta(days=60))
        case = request_reversal(deposit, requested_by=reviewer, reason=R.BANK_ERROR, details="Cheque bounced")
        assert case.status == RS.UNDER_REVIEW
        Transaction.objects.filter(pk=deposit.pk).update(approved_at=timezone.now() - timedelta(days=91))
        cancel(case, cancelled_by=reviewer)
        with pytest.raises(ReversalError, match="within 90 days"):
            request_reversal(deposit, requested_by=reviewer, reason=R.BANK_ERROR, details="Cheque bounced")

    def test_only_the_sender_or_staff_can_ask(self, approved, payee):
        original = approved()
        for outsider in (payee.primary_holder(), CustomerFactory()):
            with pytest.raises(PermissionDenied):
                request_reversal(original, requested_by=outsider, reason=R.OTHER, details="Not mine")

    @pytest.mark.parametrize(("txn_type", "reason", "message"), [
        (T.DEPOSIT, R.OTHER, "contact the bank"),
        (T.TRANSFER, R.BANK_ERROR, "Only the bank"),
    ])
    def test_customers_ask_only_about_their_transfers_and_not_for_bank_errors(self, approved, sender,
                                                                              txn_type, reason, message):
        with pytest.raises(ReversalError, match=message):
            request_reversal(approved(txn_type), requested_by=sender.primary_holder(), reason=reason, details="Help")

    def test_one_open_case_per_payment(self, asked, sender):
        case = asked()
        with pytest.raises(ReversalError, match="already open"):
            request_reversal(case.original, requested_by=sender.primary_holder(), reason=R.DUPLICATE, details="Again")
        with pytest.raises(IntegrityError), transaction.atomic():
            ReversalRequest.objects.create(original=case.original, status=RS.UNDER_REVIEW, reason=R.OTHER,
                                           details="x", requested_by=sender.primary_holder())

    def test_a_customer_can_only_have_a_few_cases_open(self, settings, asked):
        settings.REVERSALS = {**settings.REVERSALS, "MAX_OPEN_PER_CUSTOMER": 2}
        asked(), asked()
        with pytest.raises(ReversalError, match="already have 2"):
            asked()

    @pytest.mark.parametrize(("reason", "details", "message"), [
        ("", "Something", "Choose a reason"),
        (R.OTHER, "  ", "Explain what happened"),
        (R.OTHER, "x" * 501, "500 characters"),
    ])
    def test_a_reason_and_details_are_required(self, approved, sender, reason, details, message):
        with pytest.raises(ReversalError, match=message):
            request_reversal(approved(), requested_by=sender.primary_holder(), reason=reason, details=details)

    def test_what_cannot_be_reversed(self, approved, asked, sender, payee, reviewer):
        pending = TransactionFactory(account=sender, type=T.TRANSFER, recipient=payee)
        loan = TransactionFactory(account=sender, type=T.LOAN_DISBURSEMENT, status=S.APPROVED)
        case = asked()
        respond(case, responder=payee.primary_holder(), agree=True)
        case.refresh_from_db()
        for txn, message in ((pending, "Only approved"), (loan, "from its loan"),
                             (case.original, "already been reversed"), (case.reversal, "cannot itself")):
            with pytest.raises(ReversalError, match=message):
                request_reversal(txn, requested_by=reviewer, reason=R.BANK_ERROR, details="Try")


class TestRecipientAnswer:
    def test_agreeing_returns_the_money_at_once(self, asked, sender, payee):
        case = respond(asked(), responder=payee.primary_holder(), agree=True)
        assert (case.status, case.response) == (RS.REVERSED, ReversalRequest.Response.CONSENTED)
        assert state(sender, payee) == money(("1000", "0"), ("500", "0"))
        reversal = case.reversal
        assert (reversal.type, reversal.account_id, reversal.recipient_id) == (T.TRANSFER, payee.pk, sender.pk)
        assert (reversal.reverses_id, reversal.amount, reversal.approved_by) == (case.original_id, Decimal("300"), None)
        assert reversal.reversal_reason == "Sent to the wrong account: Typed the wrong account number"

    def test_customers_see_what_was_reversed(self, asked, sender, payee):
        case = respond(asked(), responder=payee.primary_holder(), agree=True)
        descriptions = [to_row(t, sender.pk).description for t in transactions_for(sender.pk)]
        assert f"Reversal of {case.original.transaction_id}" in descriptions

    def test_agreeing_recovers_only_what_is_left(self, approved, sender, payee):
        original = approved()
        BankAccount.objects.filter(pk=payee.pk).update(balance=Decimal("120"))
        case = request_reversal(original, requested_by=sender.primary_holder(), reason=R.WRONG_RECIPIENT, details="Oops")
        case = respond(case, responder=payee.primary_holder(), agree=True)
        assert case.reversal.amount == Decimal("120")
        assert state(sender, payee) == money(("820", "0"), ("0", "0"))
        assert Notification.objects.filter(recipient=sender.primary_holder(), body__contains="already spent").exists()

    def test_disputing_sends_it_to_the_bank_and_keeps_the_hold(self, asked, payee):
        case = disputed(asked(), payee)
        assert (case.status, case.response) == (RS.UNDER_REVIEW, ReversalRequest.Response.DISPUTED)
        assert case.response_note == "It was payment for goods delivered"
        assert case.review_by > timezone.now()
        assert state(payee) == money(("800", "300"))

    def test_a_dispute_must_be_explained(self, asked, payee):
        with pytest.raises(ReversalError, match="why you are keeping"):
            respond(asked(), responder=payee.primary_holder(), agree=False, note=" ")

    def test_only_the_recipient_answers_and_only_once(self, asked, sender, payee):
        case = asked()
        with pytest.raises(PermissionDenied):
            respond(case, responder=sender.primary_holder(), agree=True)
        disputed(case, payee)
        with pytest.raises(ReversalError, match="no longer waiting"):
            respond(case, responder=payee.primary_holder(), agree=True)

    def test_silence_goes_to_the_bank_not_back_to_the_sender(self, asked, sender, payee):
        case = asked()
        ReversalRequest.objects.filter(pk=case.pk).update(respond_by=timezone.now() - timedelta(minutes=1))
        assert escalate_unanswered_reversals.delay().get() == 1
        case.refresh_from_db()
        assert (case.status, case.response) == (RS.UNDER_REVIEW, ReversalRequest.Response.NO_RESPONSE)
        assert state(sender, payee) == money(("700", "0"), ("800", "300"))
        assert escalate_unanswered() == 0

    def test_a_late_answer_is_refused_and_the_case_escalated(self, asked, payee):
        case = asked()
        ReversalRequest.objects.filter(pk=case.pk).update(respond_by=timezone.now() - timedelta(minutes=1))
        with pytest.raises(ReversalError, match="time to answer has passed"):
            respond(case, responder=payee.primary_holder(), agree=True)
        case.refresh_from_db()
        assert case.status == RS.UNDER_REVIEW
        assert state(payee) == money(("800", "300"))


class TestBankDecision:
    def test_ruling_for_the_sender_moves_the_money_back(self, asked, sender, payee, reviewer):
        case = decide(disputed(asked(), payee), decided_by=reviewer, reverse=True, note="Account details mismatch")
        assert (case.status, case.decided_by, case.reversal.approved_by) == (RS.REVERSED, reviewer, reviewer)
        assert state(sender, payee) == money(("1000", "0"), ("500", "0"))

    def test_ruling_for_the_recipient_releases_the_hold(self, asked, sender, payee, reviewer):
        case = decide(disputed(asked(), payee), decided_by=reviewer, reverse=False, note="Invoice provided")
        assert (case.status, case.reversal, case.decision_note) == (RS.DECLINED, None, "Invoice provided")
        assert state(sender, payee) == money(("700", "0"), ("800", "0"))
        assert Notification.objects.filter(recipient=sender.primary_holder(), title="Reversal declined").exists()

    def test_only_a_case_under_review_is_decided_and_always_with_a_reason(self, asked, payee, reviewer):
        case = asked()
        with pytest.raises(ReversalError, match="under review"):
            decide(case, decided_by=reviewer, reverse=True, note="Skip the recipient")
        with pytest.raises(ReversalError, match="reason for the decision"):
            decide(disputed(case, payee), decided_by=reviewer, reverse=True, note="")

    def test_four_eyes(self, approved, sender, staff, reviewer):
        deposit = approved(T.DEPOSIT)
        case = request_reversal(deposit, requested_by=reviewer, reason=R.BANK_ERROR, details="Posted twice")
        with pytest.raises(SelfApprovalError):
            decide(case, decided_by=reviewer, reverse=True, note="Mine")
        with pytest.raises(PermissionDenied):
            decide(case, decided_by=CustomerFactory(), reverse=True, note="Not staff")
        paid_to_reviewer = approve_transaction(
            TransactionFactory(account=sender, type=T.TRANSFER, recipient=BankAccountFactory(holder=reviewer)),
            approved_by=staff)
        with pytest.raises(SelfApprovalError):
            request_reversal(paid_to_reviewer, requested_by=reviewer, reason=R.BANK_ERROR, details="Mine")
        decide(case, decided_by=staff, reverse=True, note="Confirmed duplicate")

    @pytest.mark.parametrize(("txn_type", "reversal_type", "held", "after"), [
        (T.DEPOSIT, T.WITHDRAWAL, "300", "1000"),
        (T.WITHDRAWAL, T.DEPOSIT, "0", "1000"),
    ])
    def test_bank_corrections_of_deposits_and_withdrawals(self, approved, sender, staff, reviewer,
                                                          txn_type, reversal_type, held, after):
        original = approved(txn_type)
        case = request_reversal(original, requested_by=reviewer, reason=R.BANK_ERROR, details="Teller error")
        assert (case.status, case.held_amount, case.respond_by) == (RS.UNDER_REVIEW, Decimal(held), None)
        assert state(sender)[0][1] == Decimal(held)
        case = decide(case, decided_by=staff, reverse=True, note="Checked the till")
        assert case.reversal.type == reversal_type
        assert state(sender) == money((after, "0"))

    def test_nothing_to_recover_is_explained(self, asked, sender, payee, reviewer):
        case = disputed(asked(), payee)
        BankAccount.objects.filter(pk=payee.pk).update(held_balance=0, balance=0)
        ReversalRequest.objects.filter(pk=case.pk).update(held_amount=0)
        with pytest.raises(ReversalError, match="nothing left"):
            decide(case, decided_by=reviewer, reverse=True, note="Fraud confirmed")


class TestWithdrawing:
    def test_the_requester_can_withdraw_and_the_hold_is_released(self, asked, sender, payee):
        case = cancel(asked(), cancelled_by=sender.primary_holder())
        assert case.status == RS.CANCELLED
        assert state(payee) == money(("800", "0"))
        with pytest.raises(ReversalError, match="already closed"):
            cancel(case, cancelled_by=sender.primary_holder())

    def test_nobody_else_can(self, asked, payee, reviewer):
        case = asked()
        for other in (payee.primary_holder(), reviewer):
            with pytest.raises(PermissionDenied):
                cancel(case, cancelled_by=other)


class TestRecord:
    def test_cases_cannot_be_deleted(self, asked):
        with pytest.raises(IntegrityError, match="cannot be deleted"), transaction.atomic():
            ReversalRequest.objects.filter(pk=asked().pk).delete()

    def test_a_reversed_case_always_links_its_reversal(self, asked):
        with pytest.raises(IntegrityError), transaction.atomic():
            ReversalRequest.objects.filter(pk=asked().pk).update(status=RS.REVERSED)


class TestQueues:
    def test_overdue_cases_are_those_past_the_deadline_of_their_stage(self, asked):
        waiting, late, deciding = asked(), asked(), asked()
        ReversalRequest.objects.filter(pk=late.pk).update(respond_by=timezone.now() - timedelta(minutes=1))
        ReversalRequest.objects.filter(pk=deciding.pk).update(status=RS.UNDER_REVIEW, respond_by=None,
                                                              review_by=timezone.now() - timedelta(minutes=1))
        assert set(ReversalRequest.objects.overdue()) == {late, deciding}
        assert list(ReversalRequest.objects.needs_decision()) == [deciding]
        assert waiting not in ReversalRequest.objects.overdue()


class TestCustomerPage:
    def test_asking_from_the_page(self, client, approved, sender, payee):
        original = approved()
        client.force_login(sender.primary_holder())
        page = client.get(reverse("bank:reversals"))
        assert original in page.context["form"].fields["original"].queryset
        assert "Bank error" not in page.content.decode()

        response = client.post(reverse("bank:reversals"), {
            "original": original.pk, "reason": R.WRONG_RECIPIENT, "details": "Wrong number"}, follow=True)
        case = ReversalRequest.objects.get(original=original)
        assert any(case.reference in str(m) for m in response.context["messages"])
        assert original not in response.context["form"].fields["original"].queryset

    def test_answering_from_the_page(self, client, asked, payee):
        case = asked()
        client.force_login(payee.primary_holder())
        page = client.get(reverse("bank:reversals"))
        assert list(page.context["awaiting_answer"]) == [case]

        url = reverse("bank:reversal-answer", args=[case.pk])
        response = client.post(url, {"decision": "dispute", "note": ""}, follow=True)
        assert any("why you are keeping" in str(m) for m in response.context["messages"])
        client.post(url, {"decision": "dispute", "note": "Goods delivered"})
        case.refresh_from_db()
        assert case.status == RS.UNDER_REVIEW

    def test_withdrawing_from_the_page(self, client, asked, sender):
        case = asked()
        client.force_login(sender.primary_holder())
        client.post(reverse("bank:reversal-withdraw", args=[case.pk]))
        case.refresh_from_db()
        assert case.status == RS.CANCELLED

    def test_strangers_cannot_see_or_touch_a_case(self, client, asked):
        case = asked()
        client.force_login(CustomerFactory())
        assert client.get(reverse("bank:reversals")).context["cases"].count() == 0
        for name in ("bank:reversal-answer", "bank:reversal-withdraw"):
            assert client.post(reverse(name, args=[case.pk]), {"decision": "agree"}).status_code == 404

    def test_the_balance_card_shows_money_on_hold(self, client, asked, payee):
        asked()
        client.force_login(payee.primary_holder())
        assert "on hold for a reversal" in client.get(reverse("bank:dashboard")).content.decode()


class TestBackOffice:
    def test_staff_open_a_case_from_the_transaction(self, staff_client, approved, sender, payee):
        original = approved()
        url = reverse("admin:bank_transaction_reverse_row", args=[original.pk])
        assert "Reverse this transaction" in staff_client.get(url).content.decode()
        response = staff_client.post(url, {"reason": R.FRAUD, "details": "Reported scam", "_form_submitted": "on"},
                                     headers={"HX-Request": "true"})
        assert response["HX-Redirect"] == reverse("admin:bank_transaction_change", args=[original.pk])
        case = ReversalRequest.objects.get(original=original)
        assert (case.status, case.requested_by.is_staff) == (RS.AWAITING_RECIPIENT, True)
        assert state(sender, payee) == money(("700", "0"), ("800", "300"))
        assert "Reversal case" in staff_client.get(
            reverse("admin:bank_transaction_change", args=[original.pk])).content.decode()

    def test_a_refused_case_is_explained(self, staff_client, sender):
        pending = TransactionFactory(account=sender)
        response = staff_client.post(reverse("admin:bank_transaction_reverse_row", args=[pending.pk]),
                                     {"reason": R.BANK_ERROR, "details": "x", "_form_submitted": "on"}, follow=True)
        assert any("Only approved" in str(m) for m in response.context["messages"])

    def test_staff_decide_from_the_queue(self, staff_client, asked, sender, payee):
        case = disputed(asked(), payee)
        queue = staff_client.get(reverse("admin:bank_reversalrequest_changelist") + "?queue=decide")
        assert case.reference in queue.content.decode()
        staff_client.post(reverse("admin:bank_reversalrequest_reverse_case", args=[case.pk]),
                          {"note": "Mismatched name", "_form_submitted": "on"}, headers={"HX-Request": "true"})
        case.refresh_from_db()
        assert case.status == RS.REVERSED
        assert state(sender, payee) == money(("1000", "0"), ("500", "0"))

    def test_overdue_cases_are_flagged(self, staff_client, asked, payee):
        case = disputed(asked(), payee)
        ReversalRequest.objects.filter(pk=case.pk).update(review_by=timezone.now() - timedelta(days=1))
        page = staff_client.get(reverse("admin:bank_reversalrequest_changelist") + "?queue=overdue")
        assert case.reference in page.content.decode() and "overdue" in page.content.decode()

    def test_staff_cannot_edit_a_balance_below_what_is_held(self, staff_client, asked, payee):
        asked()
        payee.refresh_from_db()
        assert staff_client.get(reverse("admin:bank_bankaccount_change", args=[payee.pk])).status_code == 200
        form = BankAccountForm({"type": payee.type, "status": payee.status, "balance": "100"}, instance=payee)
        assert "held for a reversal request" in str(form.errors["balance"])
        assert state(payee) == money(("800", "300"))
