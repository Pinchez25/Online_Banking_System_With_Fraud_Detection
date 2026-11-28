import pytest
from django.core.management import CommandError, call_command

from accounts.models import Account
from bank.models import Notification, Transaction
from fraud.models import RiskAssessment

pytestmark = pytest.mark.django_db(transaction=True)


def simulate(scenario, capsys):
    call_command("simulate_fraud", scenario, "--in-process", "--timeout", "10")
    return capsys.readouterr().out


def flagged_transfer():
    return Transaction.objects.select_related("risk_assessment", "account").get(type="T")


def test_a_mule_cash_out_is_blocked_by_behavioural_rules_alone(capsys):
    output = simulate("mule", capsys)
    transfer = flagged_transfer()
    rules = {hit["code"] for hit in transfer.risk_assessment.reasons}

    assert transfer.risk_assessment.decision == RiskAssessment.Decision.BLOCK
    assert transfer.risk_assessment.ml_score is None
    assert rules == {"velocity_burst", "account_drain", "new_payee_large_amount", "pass_through", "mule_fan_in"}
    assert transfer.status == Transaction.Status.REJECTED and transfer.account.is_blocked
    assert Notification.objects.filter(recipient=transfer.account, level="danger").exists()
    assert "BLOCK" in output and transfer.account.email in output


def test_an_account_takeover_is_blocked_by_the_model(capsys, active_model):
    version = active_model(0.95)
    output = simulate("takeover", capsys)
    transfer = flagged_transfer()

    assert (transfer.risk_assessment.decision, transfer.risk_assessment.model_version) == (
        RiskAssessment.Decision.BLOCK, version)
    assert transfer.amount == Account.objects.get(pk=transfer.account_id).bank_balances
    assert f"0.950 ({version.version})" in output


def test_takeover_needs_an_active_model():
    with pytest.raises(CommandError, match="No active fraud model"):
        call_command("simulate_fraud", "takeover", "--in-process")
