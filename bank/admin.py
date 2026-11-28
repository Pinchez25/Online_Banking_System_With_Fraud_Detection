from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext
from unfold.admin import ModelAdmin
from unfold.contrib.filters.admin import ChoicesDropdownFilter, RangeDateTimeFilter, RangeNumericFilter
from unfold.decorators import action, display
from unfold.enums import ActionVariant
from unfold.forms import BaseDialogForm
from unfold.widgets import UnfoldAdminTextInputWidget

from fraud.models import RiskAssessment

from .models import HELD_BY_BLOCK, Beneficiary, Card, Notification, Transaction
from .services.approval import approve_batch, reject_batch
from .services.reversals import ReversalError, reverse_transaction

HELD, REVERSED = "held", "reversed"
STATUS_COLOURS = {
    HELD: "danger",
    REVERSED: "info",
    Transaction.Status.SCREENING: "info",
    Transaction.Status.PENDING: "warning",
    Transaction.Status.APPROVED: "success",
    Transaction.Status.REJECTED: "danger",
    Transaction.Status.FAILED: "danger",
}
DECISION_COLOURS = {
    RiskAssessment.Decision.ALLOW: "success",
    RiskAssessment.Decision.REVIEW: "warning",
    RiskAssessment.Decision.BLOCK: "danger",
}
LEVEL_COLOURS = {
    Notification.Level.INFO: "info",
    Notification.Level.SUCCESS: "success",
    Notification.Level.WARNING: "warning",
    Notification.Level.DANGER: "danger",
}


class HoldFilter(admin.SimpleListFilter):
    title = _("fraud hold")
    parameter_name = HELD

    def lookups(self, request, model_admin):
        return [("yes", _("On hold")), ("no", _("Not on hold"))]

    def queryset(self, request, queryset):
        if self.value() == "yes":
            return queryset.on_hold()
        if self.value() == "no":
            return queryset.exclude(HELD_BY_BLOCK)
        return queryset


class ReversalForm(BaseDialogForm):
    reason = forms.CharField(max_length=255, label=_("Reason"), widget=UnfoldAdminTextInputWidget,
                             help_text=_("Recorded on the reversal and shown to the customer."))


def _go(request, url):
    """Redirect, including out of an htmx dialog."""
    return HttpResponse(headers={"HX-Redirect": url}) if request.headers.get("HX-Request") else redirect(url)


class TransactionApprovalMixin:
    """Approve/reject through the approval services; every admin entry point uses these."""

    def _approve(self, request, queryset):
        if not request.user.can_approve_transactions():
            self.message_user(request, _("You do not have permission to approve transactions."), messages.ERROR)
            return
        result = approve_batch(queryset=queryset, approved_by=request.user)
        if result.approved_count:
            self.message_user(request, ngettext(
                "%d transaction was successfully approved.", "%d transactions were successfully approved.",
                result.approved_count) % result.approved_count, messages.SUCCESS)
        for reference, reason in result.errors:
            self.message_user(request, f"{reference} was not approved: {reason}", messages.WARNING)
        if not result.approved_count and not result.error_count:
            self.message_user(request, _("No pending transactions were selected for approval."), messages.INFO)

    def _reject(self, request, queryset):
        if not request.user.can_approve_transactions():
            self.message_user(request, _("You do not have permission to reject transactions."), messages.ERROR)
            return
        rejected = reject_batch(queryset=queryset, approved_by=request.user)
        if rejected:
            self.message_user(request, ngettext(
                "%d transaction was rejected.", "%d transactions were rejected.", rejected) % rejected, messages.SUCCESS)
        else:
            self.message_user(request, _("No pending transactions were selected for rejection."), messages.INFO)


@admin.register(Notification)
class NotificationAdmin(ModelAdmin):
    list_display = ("title", "recipient", "kind", "level_badge", "created_at", "read_at")
    list_filter = (("kind", ChoicesDropdownFilter), ("level", ChoicesDropdownFilter), ("created_at", RangeDateTimeFilter))
    list_filter_submit = True
    search_fields = ("title", "body", "recipient__username", "recipient__email")
    readonly_fields = ("created_at", "read_at")
    list_select_related = ("recipient",)

    @display(description=_("Level"), ordering="level", label=LEVEL_COLOURS)
    def level_badge(self, obj):
        return obj.level, obj.get_level_display()


@admin.register(Transaction)
class TransactionAdmin(TransactionApprovalMixin, ModelAdmin):
    list_display = (
        "transaction_id", "account", "recipient", "type", "amount",
        "status_badge", "risk_badge", "approved_by", "date",
    )
    list_filter = (
        ("status", ChoicesDropdownFilter),
        HoldFilter,
        ("risk_assessment__decision", ChoicesDropdownFilter),
        ("type", ChoicesDropdownFilter),
        ("amount", RangeNumericFilter),
        ("date", RangeDateTimeFilter),
    )
    list_filter_submit = True
    search_fields = ("transaction_id", "account__username", "account__email", "recipient__username", "recipient__email")
    readonly_fields = ("transaction_id", "date", "approved_at", "approved_by", "correction", "risk_summary")
    list_select_related = ("account", "recipient", "approved_by", "risk_assessment", "reversal")
    actions = ["approve_selected_transactions", "reject_selected_transactions"]
    actions_row = ["approve_row", "reject_row"]
    actions_detail = ["approve_row", "reject_row", "reverse_row"]

    def has_delete_permission(self, request, obj=None):
        return False

    def has_approve_permission(self, request, obj=None):
        return request.user.can_approve_transactions()

    @display(description=_("Status"), ordering="status", label=STATUS_COLOURS)
    def status_badge(self, obj):
        if obj.status == Transaction.Status.PENDING and obj.held_by_block:
            return HELD, _("On hold")
        if hasattr(obj, "reversal"):
            return REVERSED, _("Reversed")
        return obj.status, obj.get_status_display()

    @display(description=_("Correction"))
    def correction(self, obj):
        if obj.reverses_id:
            return f"Reverses {obj.reverses.transaction_id}: {obj.reversal_reason}"
        if hasattr(obj, "reversal"):
            return f"Reversed by {obj.reversal.transaction_id}: {obj.reversal.reversal_reason}"
        return "—"

    @display(description=_("Risk"), ordering="risk_assessment__risk_score", label=DECISION_COLOURS)
    def risk_badge(self, obj):
        assessment = getattr(obj, "risk_assessment", None)
        if assessment is None:
            return None
        return assessment.decision, f"{assessment.get_decision_display()} · {assessment.risk_score:.2f}"

    @display(description=_("Fraud assessment"))
    def risk_summary(self, obj):
        assessment = getattr(obj, "risk_assessment", None)
        if assessment is None:
            return "Not scored yet"
        reasons = "; ".join(hit["detail"] for hit in assessment.reasons) or "no behavioural rules fired"
        model = f"model {assessment.ml_score:.3f}" if assessment.ml_score is not None else "rules only"
        return f"{assessment.get_decision_display()} (risk {assessment.risk_score:.3f}, {model}): {reasons}"

    def get_readonly_fields(self, request, obj=None):
        """A customer's instruction is never edited: staff only decide it, and only while it is pending."""
        if obj is None:
            return self.readonly_fields
        decided = obj.status != Transaction.Status.PENDING
        return (*self.readonly_fields, "account", "recipient", "type", "amount", *(("status",) if decided else ()))

    @admin.action(description=_("Approve selected transactions"))
    def approve_selected_transactions(self, request, queryset):
        self._approve(request, queryset)

    @admin.action(description=_("Reject selected transactions"))
    def reject_selected_transactions(self, request, queryset):
        self._reject(request, queryset)

    @action(description=_("Approve"), url_path="approve", icon="check_circle", variant=ActionVariant.SUCCESS)
    def approve_row(self, request, object_id):
        self._approve(request, Transaction.objects.filter(pk=object_id))
        return redirect(request.headers.get("referer") or reverse("admin:bank_transaction_changelist"))

    @action(description=_("Reject"), url_path="reject", icon="cancel", variant=ActionVariant.DANGER)
    def reject_row(self, request, object_id):
        self._reject(request, Transaction.objects.filter(pk=object_id))
        return redirect(request.headers.get("referer") or reverse("admin:bank_transaction_changelist"))

    @action(description=_("Reverse"), url_path="reverse", icon="undo", variant=ActionVariant.WARNING,
            permissions=["approve"], dialog={
                "title": _("Reverse this transaction"),
                "description": _("Posts the opposite movement, linked to this one. Both stay on the record."),
                "form_class": ReversalForm,
                "form_submit_text": _("Reverse"),
            })
    def reverse_row(self, request, form, object_id):
        original = Transaction.objects.get(pk=object_id)
        try:
            reversal = reverse_transaction(original, reversed_by=request.user, reason=form.cleaned_data["reason"])
        except (ReversalError, PermissionDenied) as error:
            self.message_user(request, f"{original.transaction_id} was not reversed: {error}", messages.WARNING)
        else:
            self.message_user(request, f"{original.transaction_id} was reversed by {reversal.transaction_id}.",
                              messages.SUCCESS)
        return _go(request, reverse("admin:bank_transaction_change", args=[object_id]))

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        status = form.base_fields.get("status")
        if obj is not None and status is not None:  # offer only the moves the status graph allows
            reachable = {obj.status, *obj.allowed_next_statuses()}
            status.choices = [(value, label) for value, label in Transaction.Status.choices if value in reachable]
        return form

    def save_model(self, request, obj, form, change):
        """Decisions made by editing the status go through the same services as the action buttons,
        so balances move and the approver is recorded."""
        decide = {Transaction.Status.APPROVED: self._approve, Transaction.Status.REJECTED: self._reject}
        if change and "status" in form.changed_data and obj.status in decide:
            decide[obj.status](request, Transaction.objects.filter(pk=obj.pk))
            return
        super().save_model(request, obj, form, change)


CARD_COLOURS = {Card.Status.ACTIVE: "success", Card.Status.FROZEN: "warning", Card.Status.CANCELLED: "danger"}


@admin.register(Card)
class CardAdmin(ModelAdmin):
    list_display = ("masked_number", "account", "expiry", "status_badge", "issued_at")
    list_filter = (("status", ChoicesDropdownFilter),)
    search_fields = ("account__username", "account__email", "account__account_number")
    list_select_related = ("account",)
    readonly_fields = ("account", "masked_number", "expiry_month", "expiry_year", "issued_at")
    exclude = ("number",)

    def has_add_permission(self, request):
        return False  # cards are issued when an account application is approved

    @display(description=_("Status"), ordering="status", label=CARD_COLOURS)
    def status_badge(self, obj):
        return obj.status, obj.get_status_display()


@admin.register(Beneficiary)
class BeneficiaryAdmin(ModelAdmin):
    list_display = ("nickname", "owner", "recipient", "last_used_at", "created_at")
    search_fields = ("nickname", "owner__username", "recipient__username", "recipient__account_number")
    list_select_related = ("owner", "recipient")
    readonly_fields = ("owner", "recipient", "created_at", "last_used_at")
