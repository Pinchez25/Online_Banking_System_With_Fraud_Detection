from decimal import Decimal

from django.conf import settings
from django.db import models
from django.db.models import F, Q
from django.utils.translation import gettext_lazy as _

from institution.services import format_money

MONEY = {"max_digits": 12, "decimal_places": 2}


class LoanQuerySet(models.QuerySet):
    def open(self):
        """Waiting for the co-holder, under review, or being repaid."""
        return self.filter(status__in=Loan.OPEN_STATUSES)


class Loan(models.Model):
    """Both holders of a joint account owe its loans, so an application on one waits for the other holder
    to agree before the bank reviews it."""

    class Status(models.TextChoices):
        AWAITING_CO_HOLDER = "cosign", _("Waiting for the co-holder")
        APPLIED = "applied", _("Under review")
        ACTIVE = "active", _("Active")
        REJECTED = "rejected", _("Rejected")
        REPAID = "repaid", _("Repaid")
        CANCELLED = "cancelled", _("Cancelled")

    OPEN_STATUSES = (Status.AWAITING_CO_HOLDER, Status.APPLIED, Status.ACTIVE)

    account = models.ForeignKey("bank.BankAccount", on_delete=models.PROTECT, related_name="loans",
                                verbose_name=_("Account"))
    principal = models.DecimalField(_("Amount"), **MONEY)
    term_months = models.PositiveSmallIntegerField(_("Term (months)"))
    annual_rate = models.DecimalField(_("Annual interest rate"), max_digits=5, decimal_places=4)
    monthly_instalment = models.DecimalField(_("Monthly instalment"), **MONEY)
    total_repayable = models.DecimalField(_("Total repayable"), **MONEY)
    amount_repaid = models.DecimalField(_("Repaid"), default=Decimal("0"), **MONEY)
    purpose = models.CharField(_("Purpose"), max_length=200)
    status = models.CharField(_("Status"), max_length=10, choices=Status.choices, default=Status.APPLIED)
    applied_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT,
                                   related_name="loan_applications", editable=False, verbose_name=_("Applied by"))
    co_signed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT,
                                     related_name="+", editable=False, verbose_name=_("Co-signed by"))
    co_signed_at = models.DateTimeField(_("Co-signed at"), null=True, blank=True, editable=False)
    applied_at = models.DateTimeField(_("Applied at"), auto_now_add=True)
    decided_at = models.DateTimeField(_("Decided at"), null=True, blank=True)
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT,
                                   related_name="+", verbose_name=_("Decided by"))
    disbursement = models.OneToOneField("bank.Transaction", null=True, blank=True, on_delete=models.PROTECT,
                                        related_name="disbursed_loan", verbose_name=_("Disbursement"))

    objects = LoanQuerySet.as_manager()

    class Meta:
        verbose_name = _("loan")
        verbose_name_plural = _("loans")
        ordering = ["-applied_at"]
        indexes = [models.Index(fields=["status", "-applied_at"], name="loan_status_applied_idx")]
        constraints = [
            models.UniqueConstraint(fields=["account"], condition=Q(status__in=["cosign", "applied", "active"]),
                                    name="loan_one_open_per_account"),
            models.CheckConstraint(condition=~Q(status="cosign") | Q(applied_by__isnull=False),
                                   name="loan_co_signing_has_applicant"),
            models.CheckConstraint(condition=Q(co_signed_by__isnull=True) | ~Q(co_signed_by=F("applied_by")),
                                   name="loan_co_signer_is_another_holder"),
            models.CheckConstraint(condition=Q(amount_repaid__lte=F("total_repayable")), name="loan_not_overpaid"),
            models.CheckConstraint(condition=Q(principal__gt=0), name="loan_principal_positive"),
        ]

    def __str__(self):
        return f"Loan #{self.pk} · {format_money(self.principal)}"

    @property
    def outstanding(self) -> Decimal:
        return self.total_repayable - self.amount_repaid

    @property
    def next_payment(self) -> Decimal:
        """One instalment, or what is left if that is less."""
        return min(self.monthly_instalment, self.outstanding)

    @property
    def instalments_paid(self) -> int:
        return int(self.amount_repaid // self.monthly_instalment) if self.monthly_instalment else 0


class LoanRepayment(models.Model):
    loan = models.ForeignKey(Loan, on_delete=models.PROTECT, related_name="repayments", verbose_name=_("Loan"))
    transaction = models.OneToOneField("bank.Transaction", on_delete=models.PROTECT, related_name="loan_repayment",
                                       verbose_name=_("Transaction"))
    created_at = models.DateTimeField(_("Created at"), auto_now_add=True)

    class Meta:
        verbose_name = _("loan repayment")
        verbose_name_plural = _("loan repayments")
        ordering = ["-created_at"]
