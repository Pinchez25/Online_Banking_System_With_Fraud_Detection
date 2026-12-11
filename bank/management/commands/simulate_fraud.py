import uuid
from contextlib import nullcontext

from django.core.management.base import BaseCommand, CommandError

from bank import simulation
from fraud.models import FraudModelVersion, RiskAssessment

PASSWORD = "Passw0rd!sim"


class Command(BaseCommand):
    help = ("Drive a fraudulent transaction through the real screening pipeline and show the result. "
            "'takeover' is flagged by the trained model; 'mule' by behavioural rules alone, so it needs no model.")

    def add_arguments(self, parser):
        parser.add_argument("scenario", choices=sorted(simulation.SCENARIOS))
        parser.add_argument("--in-process", action="store_true",
                            help="Screen in this process instead of through Kafka and the workers.")
        parser.add_argument("--timeout", type=float, default=60.0)

    def handle(self, *args, scenario, in_process, timeout, **options):
        if scenario == "takeover" and not FraudModelVersion.objects.filter(is_active=True).exists():
            raise CommandError("No active fraud model. Train one (bank_manage train_fraud_model --inline), "
                               "or run the 'mule' scenario, which needs no model.")

        tag = uuid.uuid4().hex[:6]
        victim = simulation.open_account(f"sim-victim-{tag}", balance="120000", password=PASSWORD,
                                         first_name="Victim", last_name=tag)
        mule = simulation.open_account(f"sim-mule-{tag}", password=PASSWORD, first_name="Mule", last_name=tag)

        run = simulation.run_in_process() if in_process else nullcontext()
        with run:
            try:
                transfer = simulation.SCENARIOS[scenario](victim, mule, timeout=timeout)
            except simulation.PipelineTimeout as error:
                raise CommandError(str(error)) from error
        self.report(transfer, victim)

    def report(self, transfer, victim):
        transfer.refresh_from_db()
        victim.refresh_from_db()
        assessment = RiskAssessment.objects.select_related("model_version").get(transaction=transfer)
        ml = f"{assessment.ml_score:.3f} ({assessment.model_version.version})" if assessment.ml_score is not None \
            else "not used"
        style = self.style.ERROR if assessment.decision == RiskAssessment.Decision.BLOCK else self.style.WARNING

        self.stdout.write(style(f"\n{assessment.get_decision_display().upper()}: transfer {transfer.transaction_id}, "
                                f"{transfer.amount:,.2f} to account {transfer.recipient.number}"))
        self.stdout.write(f"  Risk score   {assessment.risk_score:.3f}   (block at >= 0.9)")
        self.stdout.write(f"  Model score  {ml}")
        for hit in assessment.reasons:
            self.stdout.write(f"  Rule         {hit['code']}: {hit['detail']}")
        self.stdout.write(f"  Transaction  {transfer.get_status_display()}")
        self.stdout.write(f"  Victim       {'BLOCKED' if victim.has_blocked_holder() else 'not blocked'}")
        self.stdout.write(
            f"\nSee the effect: sign in as {victim.primary_holder().email} / {PASSWORD} (a blocked customer stays signed "
            "in, read-only), "
            "or open Fraud > Risk assessments and Customers > Blocked customers in /admin/."
        )
