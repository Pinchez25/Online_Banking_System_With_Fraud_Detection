from django import forms
from django.contrib import admin, messages
from django.contrib.auth.admin import GroupAdmin as BaseGroupAdmin
from django.contrib.auth.admin import UserAdmin
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied
from django.urls import reverse
from django.utils.html import format_html, format_html_join
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext
from unfold.admin import ModelAdmin, StackedInline, TabularInline
from unfold.contrib.filters.admin import BooleanRadioFilter, ChoicesDropdownFilter
from unfold.decorators import action, display
from unfold.enums import ActionVariant
from unfold.forms import AdminPasswordChangeForm, BaseDialogForm, UserChangeForm, UserCreationForm
from unfold.widgets import UnfoldAdminSelectWidget, UnfoldAdminTextareaWidget

from bank.admin_helpers import hx_redirect
from bank.models import AccountHolder
from bank.services.onboarding import KYCError, approve_kyc, reject_kyc, request_kyc_changes

from .models import KYC, MemberContact, NextOfKin, Profile, User
from .services import deactivate_customers, unblock_customers

admin.site.unregister(Group)


@admin.register(Group)
class GroupAdmin(BaseGroupAdmin, ModelAdmin):
    pass


class HoldingInline(TabularInline):
    model = AccountHolder
    fk_name = "customer"
    fields = readonly_fields = ("account", "role", "added_at")
    extra = 0
    can_delete = False
    verbose_name_plural = _("Bank accounts")

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(User)
class CustomerAdmin(UserAdmin, ModelAdmin):
    form = UserChangeForm
    add_form = UserCreationForm
    change_password_form = AdminPasswordChangeForm
    list_display = ("username", "email", "status_badge", "date_joined")
    list_filter = (
        ("kyc__status", ChoicesDropdownFilter),
        ("is_blocked", BooleanRadioFilter),
        ("is_active", BooleanRadioFilter),
        ("is_staff", BooleanRadioFilter),
    )
    list_filter_submit = True
    search_fields = ("username", "email", "kyc__id_number", "bank_accounts__number")
    ordering = ("-date_joined",)
    list_per_page = 25
    actions = ["deactivate_selected_customers", "unblock_selected_customers"]
    readonly_fields = ("kyc_link", "last_login", "date_joined", "deactivated_at")
    list_select_related = ("kyc",)
    inlines = [HoldingInline]
    fieldsets = (
        (None, {"fields": ("email", "username", "password")}),
        (_("Personal info"), {"fields": ("first_name", "last_name")}),
        (_("Standing"), {"fields": ("kyc_link", "is_blocked")}),
        (_("Permissions"), {
            "classes": ("collapse",),
            "fields": ("is_active", "is_staff", "is_superuser", "groups", "user_permissions"),
        }),
        (_("Important dates"), {"fields": ("last_login", "date_joined", "deactivated_at")}),
    )
    add_fieldsets = (
        (None, {"classes": ("wide",), "fields": ("email", "username", "password1", "password2")}),
    )

    @display(description=_("Status"), ordering="kyc__status",
             label={"approved": "success", "submitted": "warning", "changes": "warning", "blocked": "danger",
                    "rejected": "danger", "inactive": "info", "staff": "info", "none": "info"})
    def status_badge(self, obj):
        if obj.is_blocked:
            return "blocked", _("Blocked")
        if not obj.is_active:
            return "inactive", _("Deactivated")
        if obj.is_staff:
            return "staff", _("Staff")
        kyc = getattr(obj, "kyc", None)
        return (kyc.status, kyc.get_status_display()) if kyc else ("none", _("Not verified"))

    @display(description=_("KYC"))
    def kyc_link(self, obj):
        kyc = getattr(obj, "kyc", None)
        if kyc is None:
            return _("Not submitted")
        url = reverse("admin:accounts_kyc_change", args=[kyc.pk])
        return format_html('<a href="{}">{}</a>', url, kyc.get_status_display())

    @admin.action(description=_("Deactivate selected customers"))
    def deactivate_selected_customers(self, request, queryset):
        count = deactivate_customers(queryset)
        self.message_user(
            request, ngettext("%d customer was deactivated.", "%d customers were deactivated.", count) % count,
            messages.SUCCESS,
        )

    @admin.action(description=_("Unblock selected customers"))
    def unblock_selected_customers(self, request, queryset):
        count = unblock_customers(queryset)
        self.message_user(
            request, ngettext("%d customer was unblocked.", "%d customers were unblocked.", count) % count,
            messages.SUCCESS,
        )

    def has_delete_permission(self, request, obj=None):
        return False


class NextOfKinInline(StackedInline):
    model = NextOfKin
    extra = 0
    tab = True


class MemberContactInline(TabularInline):
    model = MemberContact
    extra = 0
    fields = ("contact_value", "is_primary", "confirmed", "valid", "active")


@admin.register(Profile)
class ProfileAdmin(ModelAdmin):
    list_display = ("first_name", "last_name", "user", "phone_number", "city")
    search_fields = ("user__username", "user__email", "first_name", "last_name")
    list_select_related = ("user",)
    autocomplete_fields = ("user",)
    inlines = (MemberContactInline, NextOfKinInline)
    list_per_page = 25

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("contacts")


class ApproveKYCForm(BaseDialogForm):
    risk = forms.ChoiceField(choices=KYC.Risk.choices, label=_("Risk rating"), widget=UnfoldAdminSelectWidget,
                             help_text=_("Politically exposed people should be rated high."))


class KYCNoteForm(BaseDialogForm):
    note = forms.CharField(max_length=500, label=_("Note to the customer"), widget=UnfoldAdminTextareaWidget,
                           help_text=_("Shown to the customer."))


def _preview(file) -> str:
    if file.name.lower().endswith(".pdf"):
        return format_html('<span style="font-weight:600">{}</span>', _("Open PDF"))
    return format_html('<img src="{}" alt="" style="max-width:220px;max-height:160px;border-radius:6px">', file.url)


@admin.register(KYC)
class KYCAdmin(ModelAdmin):
    list_display = ("user", "id_type", "id_number", "pep_badge", "status_badge", "risk_rating", "submitted_at")
    list_filter = (("status", ChoicesDropdownFilter), ("risk_rating", ChoicesDropdownFilter), "is_pep")
    list_filter_submit = True
    search_fields = ("user__username", "user__email", "user__first_name", "user__last_name", "id_number", "kra_pin")
    list_select_related = ("user",)
    list_per_page = 25
    actions_detail = ["approve_kyc", "request_changes", "reject_kyc"]
    fieldsets = (
        (None, {"fields": ("user", "status", "submitted_at")}),
        (_("Identity"), {"fields": ("id_type", "id_number", "date_of_birth", "kra_pin")}),
        (_("Documents"), {"fields": ("documents",)}),
        (_("Contact"), {"fields": ("phone_number", "address")}),
        (_("Work and money"), {"fields": ("occupation", "employer", "source_of_funds", "monthly_income", "is_pep",
                                          "first_account_type")}),
        (_("Review"), {"fields": ("suggested_risk_display", "risk_rating", "reviewed_by", "reviewed_at",
                                  "review_note")}),
    )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("user__profile", "reviewed_by")

    def get_readonly_fields(self, request, obj=None):
        return [f for fieldset in self.fieldsets for f in fieldset[1]["fields"]]

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_review_permission(self, request, object_id=None):
        if not request.user.has_perm("accounts.change_kyc"):
            return False
        return object_id is None or KYC.objects.filter(pk=object_id, status=KYC.Status.SUBMITTED).exists()

    @display(description=_("Status"), ordering="status",
             label={"submitted": "warning", "changes": "info", "approved": "success", "rejected": "danger"})
    def status_badge(self, obj):
        return obj.status, obj.get_status_display()

    @display(description=_("PEP"), boolean=True, ordering="is_pep")
    def pep_badge(self, obj):
        return obj.is_pep

    @display(description=_("Phone number"))
    def phone_number(self, obj):
        return obj.user.profile.phone_number

    @display(description=_("Address"))
    def address(self, obj):
        profile = obj.user.profile
        return ", ".join(part for part in (profile.address, profile.city, profile.postal_code) if part)

    @display(description=_("Documents"))
    def documents(self, obj):
        """Each upload behind a signed link that expires within minutes; images are previewed."""
        items = [(field, getattr(obj, field.name)) for field in (KYC._meta.get_field(name)
                                                                 for name in ("id_front", "id_back", "selfie"))]
        uploaded = [(field.verbose_name, file) for field, file in items if file]
        if not uploaded:
            return _("None uploaded")
        return format_html_join("", '<figure style="display:inline-block;margin:0 16px 8px 0">'
                                    '<a href="{}" target="_blank" rel="noopener noreferrer">'
                                    '{}</a><figcaption>{}</figcaption></figure>',
                                ((file.url, _preview(file), label) for label, file in uploaded))

    @display(description=_("Suggested risk"))
    def suggested_risk_display(self, obj):
        return KYC.Risk(obj.suggested_risk).label

    def _review(self, request, object_id, decide, done):
        kyc = KYC.objects.select_related("user").get(pk=object_id)
        try:
            decide(kyc)
        except (KYCError, PermissionDenied) as error:
            self.message_user(request, str(error), messages.WARNING)
        else:
            self.message_user(request, f"{kyc.user.get_full_name() or kyc.user.username}: {done}", messages.SUCCESS)
        return hx_redirect(request, reverse("admin:accounts_kyc_change", args=[object_id]))

    @action(description=_("Approve & open"), url_path="approve", icon="how_to_reg", variant=ActionVariant.SUCCESS,
            permissions=["review"], dialog={
                "title": _("Verify this customer"),
                "description": _("Opens the account they chose."),
                "form_class": ApproveKYCForm,
                "form_submit_text": _("Approve & open"),
            })
    def approve_kyc(self, request, form, object_id):
        return self._review(request, object_id,
                            lambda kyc: approve_kyc(kyc, reviewer=request.user, risk=form.cleaned_data["risk"]),
                            _("verified; account opened."))

    @action(description=_("Ask for changes"), url_path="request-changes", icon="edit_note",
            variant=ActionVariant.WARNING, permissions=["review"], dialog={
                "title": _("Ask the customer to fix their details"),
                "description": _("They can correct the form and send it again."),
                "form_class": KYCNoteForm,
                "form_submit_text": _("Ask for changes"),
            })
    def request_changes(self, request, form, object_id):
        return self._review(request, object_id,
                            lambda kyc: request_kyc_changes(kyc, reviewer=request.user, note=form.cleaned_data["note"]),
                            _("asked for changes."))

    @action(description=_("Reject"), url_path="reject", icon="person_off", variant=ActionVariant.DANGER,
            permissions=["review"], dialog={
                "title": _("Reject this application"),
                "description": _("The customer can't resubmit. No account is opened."),
                "form_class": KYCNoteForm,
                "form_submit_text": _("Reject"),
            })
    def reject_kyc(self, request, form, object_id):
        return self._review(request, object_id,
                            lambda kyc: reject_kyc(kyc, reviewer=request.user, note=form.cleaned_data["note"]),
                            _("rejected."))
