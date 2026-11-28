"""Push real transactions through the live pipeline and assert the outcomes.

Requires the Celery worker and both Kafka consumer groups to be running.
Works with or without a trained model: risky scenarios must be escalated
(review or block), never allowed. The smoke-* accounts and their transactions
stay on the record, like any other ledger entries.
"""
import uuid

from django.core.management.base import BaseCommand, CommandError

from bank import simulation
from bank.services.transactions import request_transaction
from fraud.models import RiskAssessment

ALLOW = {RiskAssessment.Decision.ALLOW}
ESCALATED = {RiskAssessment.Decision.REVIEW, RiskAssessment.Decision.BLOCK}


class Command(BaseCommand):
    help = "End-to-end smoke test of request -> Kafka -> fraud scorer -> decision."

    def add_arguments(self, parser):
        parser.add_argument("--timeout", type=float, default=60.0)

    def handle(self, *args, timeout, **options):
        tag = uuid.uuid4().hex[:8]

        def account(name, balance):
            return simulation.open_account(f"smoke-{name}-{tag}", balance=balance)

        alice, bob = account("alice", "50000"), account("bob", "20000")
        victim, mule = account("victim", "181000"), account("mule", "0")
        burst = account("burst", "100000")

        scenarios = {
            "normal transfer": (ALLOW, request_transaction(account=alice, txn_type="T", amount="1500", recipient=bob)),
            "balance drain to new empty payee": (
                ESCALATED, request_transaction(account=victim, txn_type="T", amount="181000", recipient=mule),
            ),
        }
        burst_txns = [request_transaction(account=burst, txn_type="W", amount="200") for _ in range(6)]
        scenarios["6th withdrawal within an hour"] = (ESCALATED, burst_txns[-1])

        screened = [txn for _, txn in scenarios.values()] + burst_txns
        try:
            waited = simulation.await_screening(screened, timeout)
        except simulation.PipelineTimeout as error:
            raise CommandError(str(error)) from error
        self.stdout.write(f"Screened {len(screened)} transactions in {waited:.2f}s")

        failures = []
        for label, (expected, txn) in scenarios.items():
            assessment = RiskAssessment.objects.get(transaction_id=txn.pk)
            ok = assessment.decision in expected
            self.stdout.write(
                f"  [{'ok' if ok else 'FAIL'}] {label}: {assessment.decision} "
                f"(risk {assessment.risk_score:.3f}, rules {[r['code'] for r in assessment.reasons]})"
            )
            if not ok:
                failures.append(label)
        if failures:
            raise CommandError(f"Unexpected decisions: {failures}")
        self.stdout.write(self.style.SUCCESS("Pipeline smoke test passed."))
