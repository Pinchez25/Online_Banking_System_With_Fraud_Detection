from django.contrib import admin, messages
from django.contrib.auth.admin import GroupAdmin as BaseGroupAdmin
from django.contrib.auth.admin import UserAdmin
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext
from unfold.admin import ModelAdmin, StackedInline, TabularInline
from unfold.contrib.filters.admin import BooleanRadioFilter, ChoicesDropdownFilter
from unfold.decorators import action, display
from unfold.enums import ActionVariant
from unfold.forms import AdminPasswordChangeForm, UserChangeForm, UserCreationForm

from bank.models import AccountHolder
from bank.services.onboarding import ApplicationError, approve_application, reject_application

from .models import NextOfKin, Profile, User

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
    list_display = ("username", "email", "national_id", "status_badge", "date_joined")
    list_filter = (
        ("status", ChoicesDropdownFilter),
        ("is_blocked", BooleanRadioFilter),
        ("is_active", BooleanRadioFilter),
        ("is_staff", BooleanRadioFilter),
    )
    list_filter_submit = True
    search_fields = ("username", "email", "national_id", "bank_accounts__number")
    ordering = ("-date_joined",)
    list_per_page = 25
    actions = ["deactivate_selected_customers", "unblock_selected_customers"]
    readonly_fields = ("status", "last_login", "date_joined", "deactivated_at")
    actions_row = ["approve_application_row", "reject_application_row"]
    actions_detail = ["approve_application_row", "reject_application_row"]
    inlines = [HoldingInline]
    fieldsets = (
        (None, {"fields": ("email", "username", "password")}),
        (_("Personal info"), {"fields": ("first_name", "last_name", "national_id")}),
        (_("Standing"), {"fields": ("status", "is_blocked")}),
        (_("Permissions"), {
            "classes": ("collapse",),
            "fields": ("is_active", "is_staff", "is_superuser", "groups", "user_permissions"),
        }),
        (_("Important dates"), {"fields": ("last_login", "date_joined", "deactivated_at")}),
    )
    add_fieldsets = (
        (None, {"classes": ("wide",), "fields": ("email", "username", "password1", "password2")}),
    )

    @display(description=_("Status"), ordering="status",
             label={"active": "success", "pending": "warning", "blocked": "danger", "rejected": "danger",
                    "inactive": "info"})
    def status_badge(self, obj):
        if obj.is_blocked:
            return "blocked", _("Blocked")
        if not obj.is_active:
            return "inactive", _("Deactivated")
        return obj.status, obj.get_status_display()

    def _decide(self, request, object_id, decide, verb):
        customer = User.objects.get(pk=object_id)
        try:
            decide(customer, reviewer=request.user)
            self.message_user(request, f"{customer.username}'s application was {verb}.", messages.SUCCESS)
        except (ApplicationError, PermissionDenied) as error:
            self.message_user(request, str(error), messages.WARNING)
        return redirect(request.headers.get("referer") or reverse("admin:accounts_user_changelist"))

    @action(description=_("Approve & open"), url_path="approve-application", icon="how_to_reg",
            variant=ActionVariant.SUCCESS, permissions=["change"])
    def approve_application_row(self, request, object_id):
        return self._decide(request, object_id, approve_application, "approved: account opened and card issued")

    @action(description=_("Reject"), url_path="reject-application", icon="person_off",
            variant=ActionVariant.DANGER, permissions=["change"])
    def reject_application_row(self, request, object_id):
        return self._decide(request, object_id, reject_application, "rejected")

    @admin.action(description=_("Deactivate selected customers"))
    def deactivate_selected_customers(self, request, queryset):
        count = 0
        for customer in queryset.filter(is_active=True).iterator():
            customer.deactivate()
            count += 1
        self.message_user(
            request, ngettext("%d customer was deactivated.", "%d customers were deactivated.", count) % count,
            messages.SUCCESS,
        )

    @admin.action(description=_("Unblock selected customers"))
    def unblock_selected_customers(self, request, queryset):
        count = queryset.filter(is_blocked=True).update(is_blocked=False)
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


@admin.register(Profile)
class ProfileAdmin(ModelAdmin):
    list_display = ("first_name", "last_name", "user", "phone_number", "city")
    search_fields = ("user__username", "user__email", "first_name", "last_name")
    list_select_related = ("user",)
    autocomplete_fields = ("user",)
    inlines = (NextOfKinInline,)
    list_per_page = 25
