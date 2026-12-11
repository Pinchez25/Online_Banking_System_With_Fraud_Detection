from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.http import HttpResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext
from unfold.admin import ModelAdmin, TabularInline
from unfold.contrib.filters.admin import ChoicesDropdownFilter, RangeDateTimeFilter, RangeNumericFilter
from unfold.decorators import action, display
from unfold.enums import ActionVariant
from unfold.forms import BaseDialogForm
from unfold.widgets import UnfoldAdminSelectWidget, UnfoldAdminTextareaWidget

from fraud.models import RiskAssessment
from institution.services import format_money

from .models import (
    AccountHolder,
    AccountRequest,
    BankAccount,
    Beneficiary,
    Card,
    CardDetailsAccess,
    Notification,
    ReversalRequest,
    Transaction,
    held_by_block,
)
from .services.account_requests import AccountRequestError, approve_account_request, reject_account_request
from .services.approval import approve_batch, reject_batch
from .services.reversals import ReversalError, decide, request_reversal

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
            return queryset.exclude(held_by_block())
        return queryset


class ReversalForm(BaseDialogForm):
    reason = forms.ChoiceField(choices=ReversalRequest.Reason.choices, label=_("Reason"),
                               widget=UnfoldAdminSelectWidget)
    details = forms.CharField(max_length=500, label=_("Details"), widget=UnfoldAdminTextareaWidget,
                              help_text=_("Recorded on the case and shown to the customer."))


class DecisionForm(BaseDialogForm):
    note = forms.CharField(max_length=500, label=_("Reason for the decision"), widget=UnfoldAdminTextareaWidget,
                           help_text=_("Shown to both customers."))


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
    search_fields = ("transaction_id", "account__number", "recipient__number", "account__holders__email",
                     "recipient__holders__email")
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
        if case := obj.reversal_requests.filter(status__in=ReversalRequest.OPEN_STATUSES).first():
            return f"Reversal case {case.reference}: {case.get_status_display()}"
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
                "description": _("Opens a reversal case and holds the money on the account that would give it "
                                 "back. A transfer's recipient is asked to agree first; anything else, or a "
                                 "dispute, goes to another staff member to decide."),
                "form_class": ReversalForm,
                "form_submit_text": _("Open case"),
            })
    def reverse_row(self, request, form, object_id):
        original = Transaction.objects.get(pk=object_id)
        try:
            case = request_reversal(original, requested_by=request.user, reason=form.cleaned_data["reason"],
                                    details=form.cleaned_data["details"])
        except (ReversalError, PermissionDenied) as error:
            self.message_user(request, f"{original.transaction_id} was not reversed: {error}", messages.WARNING)
        else:
            self.message_user(request, f"Reversal case {case.reference} opened for {original.transaction_id}: "
                                       f"{case.get_status_display().lower()}.", messages.SUCCESS)
        return _go(request, reverse("admin:bank_transaction_change", args=[object_id]))

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        status = form.base_fields.get("status")
        if obj is not None and status is not None:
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


REVERSAL_COLOURS = {
    "overdue": "danger",
    ReversalRequest.Status.AWAITING_RECIPIENT: "warning",
    ReversalRequest.Status.UNDER_REVIEW: "warning",
    ReversalRequest.Status.REVERSED: "success",
    ReversalRequest.Status.DECLINED: "info",
    ReversalRequest.Status.CANCELLED: "info",
}


class ReversalQueueFilter(admin.SimpleListFilter):
    title = _("queue")
    parameter_name = "queue"

    def lookups(self, request, model_admin):
        return [("decide", _("Needs a decision")), ("overdue", _("Past its deadline"))]

    def queryset(self, request, queryset):
        now = timezone.now()
        if self.value() == "decide":
            return queryset.filter(status=ReversalRequest.Status.UNDER_REVIEW)
        if self.value() == "overdue":
            return queryset.filter(Q(status=ReversalRequest.Status.AWAITING_RECIPIENT, respond_by__lt=now)
                                   | Q(status=ReversalRequest.Status.UNDER_REVIEW, review_by__lt=now))
        return queryset


@admin.register(ReversalRequest)
class ReversalRequestAdmin(ModelAdmin):
    list_display = ("reference", "original", "amount", "reason", "status_badge", "held_amount",
                    "deadline", "requested_by", "requested_at")
    list_filter = (ReversalQueueFilter, ("status", ChoicesDropdownFilter), ("reason", ChoicesDropdownFilter),
                   ("requested_at", RangeDateTimeFilter))
    list_filter_submit = True
    search_fields = ("reference", "original__transaction_id", "original__account__number",
                     "original__recipient__number")
    list_select_related = ("original", "requested_by")
    actions_detail = ["reverse_case", "decline_case"]
    fieldsets = (
        (None, {"fields": ("reference", "original", "amount", "status", "reason", "details",
                           "requested_by", "requested_at")}),
        (_("Hold"), {"fields": ("held_account", "held_amount")}),
        (_("Recipient"), {"fields": ("respond_by", "response", "response_note", "responded_at")}),
        (_("Decision"), {"fields": ("review_by", "decided_by", "decided_at", "decision_note", "reversal")}),
    )

    def get_readonly_fields(self, request, obj=None):
        return [f for fieldset in self.fieldsets for f in fieldset[1]["fields"]]

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_decide_permission(self, request, object_id=None):
        return request.user.can_approve_transactions()

    @display(description=_("Amount"), ordering="original__amount")
    def amount(self, obj):
        return obj.original.amount

    @display(description=_("Deadline"))
    def deadline(self, obj):
        if obj.status == ReversalRequest.Status.AWAITING_RECIPIENT:
            return obj.respond_by
        return obj.review_by if obj.is_open else None

    @display(description=_("Status"), ordering="status", label=REVERSAL_COLOURS)
    def status_badge(self, obj):
        if obj.overdue:
            return "overdue", f"{obj.get_status_display()} · {_('overdue')}"
        return obj.status, obj.get_status_display()

    def _decide(self, request, object_id, form, *, reverse_it):
        case = ReversalRequest.objects.get(pk=object_id)
        try:
            decide(case, decided_by=request.user, reverse=reverse_it, note=form.cleaned_data["note"])
        except (ReversalError, PermissionDenied) as error:
            self.message_user(request, f"{case.reference} was not decided: {error}", messages.WARNING)
        else:
            outcome = _("reversed") if reverse_it else _("declined")
            self.message_user(request, f"{case.reference} was {outcome}.", messages.SUCCESS)
        return _go(request, reverse("admin:bank_reversalrequest_change", args=[object_id]))

    @action(description=_("Reverse"), url_path="reverse", icon="undo", variant=ActionVariant.WARNING,
            permissions=["decide"], dialog={
                "title": _("Rule for the reversal"),
                "description": _("Takes the money back, using the hold first, and returns it."),
                "form_class": DecisionForm,
                "form_submit_text": _("Reverse"),
            })
    def reverse_case(self, request, form, object_id):
        return self._decide(request, object_id, form, reverse_it=True)

    @action(description=_("Decline"), url_path="decline", icon="block", variant=ActionVariant.DANGER,
            permissions=["decide"], dialog={
                "title": _("Rule against the reversal"),
                "description": _("Closes the case and releases the held money to the account holder."),
                "form_class": DecisionForm,
                "form_submit_text": _("Decline"),
            })
    def decline_case(self, request, form, object_id):
        return self._decide(request, object_id, form, reverse_it=False)


CARD_COLOURS = {Card.Status.ACTIVE: "success", Card.Status.FROZEN: "warning", Card.Status.CANCELLED: "danger"}


class CardDetailsAccessInline(TabularInline):
    model = CardDetailsAccess
    fields = readonly_fields = ("created_at", "succeeded", "ip_address")
    extra = 0
    can_delete = False
    verbose_name_plural = _("Requests to view card details")

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(Card)
class CardAdmin(ModelAdmin):
    list_display = ("masked_number", "holder", "account", "expiry", "status_badge", "issued_at")
    list_filter = (("status", ChoicesDropdownFilter),)
    search_fields = ("holder__username", "holder__email", "account__number", "last4")
    list_select_related = ("account", "holder")
    readonly_fields = ("account", "holder", "masked_number", "expiry_month", "expiry_year", "issued_at")
    inlines = [CardDetailsAccessInline]

    def has_add_permission(self, request):
        return False

    @display(description=_("Status"), ordering="status", label=CARD_COLOURS)
    def status_badge(self, obj):
        return obj.status, obj.get_status_display()


@admin.register(Beneficiary)
class BeneficiaryAdmin(ModelAdmin):
    list_display = ("nickname", "owner", "recipient", "last_used_at", "created_at")
    search_fields = ("nickname", "owner__username", "owner__email", "recipient__number")
    list_select_related = ("owner", "recipient")
    readonly_fields = ("owner", "recipient", "created_at", "last_used_at")


class AccountHolderInline(TabularInline):
    model = AccountHolder
    fields = ("customer", "role", "added_at")
    readonly_fields = ("added_at",)
    autocomplete_fields = ("customer",)
    extra = 0


class BankAccountForm(forms.ModelForm):
    class Meta:
        model = BankAccount
        fields = ("type", "status", "balance")

    def clean_balance(self):
        balance = self.cleaned_data["balance"]
        if balance is not None and balance < self.instance.held_balance:
            raise forms.ValidationError(
                _("%(held)s of this balance is held for a reversal request, so it cannot go below that.")
                % {"held": format_money(self.instance.held_balance)})
        return balance


ACCOUNT_COLOURS = {
    BankAccount.Status.ACTIVE: "success",
    BankAccount.Status.FROZEN: "warning",
    BankAccount.Status.CLOSED: "info",
}


@admin.register(BankAccount)
class BankAccountAdmin(ModelAdmin):
    form = BankAccountForm
    list_display = ("number", "type", "holder_names", "balance", "held_balance", "status_badge", "opened_at")
    list_filter = (("status", ChoicesDropdownFilter), ("type", ChoicesDropdownFilter))
    list_filter_submit = True
    search_fields = ("number", "holders__username", "holders__email", "holders__kyc__id_number")
    readonly_fields = ("number", "held_balance", "opened_at")
    fields = ("number", "type", "status", "balance", "held_balance", "opened_at")
    inlines = [AccountHolderInline]
    list_per_page = 25

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("holders")

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @display(description=_("Holders"))
    def holder_names(self, obj):
        return ", ".join(holder.get_full_name() or holder.username for holder in obj.holders.all())

    @display(description=_("Status"), ordering="status", label=ACCOUNT_COLOURS)
    def status_badge(self, obj):
        return obj.status, obj.get_status_display()


class AccountRequestNoteForm(BaseDialogForm):
    note = forms.CharField(max_length=500, label=_("Reason"), widget=UnfoldAdminTextareaWidget,
                           help_text=_("Shown to both customers."))


@admin.register(AccountRequest)
class AccountRequestAdmin(ModelAdmin):
    list_display = ("requested_by", "co_holder", "type", "status_badge", "requested_at", "account")
    list_filter = (("status", ChoicesDropdownFilter), ("type", ChoicesDropdownFilter))
    list_filter_submit = True
    search_fields = ("requested_by__username", "requested_by__email", "co_holder__username", "co_holder__email",
                     "account__number")
    list_select_related = ("requested_by", "co_holder", "account")
    actions_detail = ["approve_request", "reject_request"]
    fields = ("requested_by", "co_holder", "type", "status", "requested_at", "responded_at", "decided_by",
              "decided_at", "decision_note", "account")
    readonly_fields = fields

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_decide_permission(self, request, object_id=None):
        if not request.user.has_perm("bank.change_accountrequest"):
            return False
        return object_id is None or AccountRequest.objects.filter(
            pk=object_id, status=AccountRequest.Status.UNDER_REVIEW).exists()

    @display(description=_("Status"), ordering="status",
             label={"awaiting": "info", "review": "warning", "opened": "success", "declined": "info",
                    "rejected": "danger", "cancelled": "info"})
    def status_badge(self, obj):
        return obj.status, obj.get_status_display()

    def _decide(self, request, object_id, decide, done):
        account_request = AccountRequest.objects.get(pk=object_id)
        try:
            decide(account_request)
        except (AccountRequestError, PermissionDenied) as error:
            self.message_user(request, str(error), messages.WARNING)
        else:
            self.message_user(request, done, messages.SUCCESS)
        return _go(request, reverse("admin:bank_accountrequest_change", args=[object_id]))

    @action(description=_("Approve & open"), url_path="approve", icon="group_add", variant=ActionVariant.SUCCESS,
            permissions=["decide"])
    def approve_request(self, request, object_id):
        return self._decide(request, object_id, lambda r: approve_account_request(r, reviewer=request.user),
                            _("The joint account was opened."))

    @action(description=_("Reject"), url_path="reject", icon="block", variant=ActionVariant.DANGER,
            permissions=["decide"], dialog={
                "title": _("Reject this joint account"),
                "description": _("Both customers are told why."),
                "form_class": AccountRequestNoteForm,
                "form_submit_text": _("Reject"),
            })
    def reject_request(self, request, form, object_id):
        return self._decide(request, object_id,
                            lambda r: reject_account_request(r, reviewer=request.user, note=form.cleaned_data["note"]),
                            _("The request was rejected."))
