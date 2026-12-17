import logging
from uuid import UUID

from django.contrib import messages
from django.contrib.auth import login, logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.views import (
    LoginView,
    LogoutView,
    PasswordChangeDoneView,
    PasswordChangeView,
    PasswordResetCompleteView,
    PasswordResetConfirmView,
    PasswordResetDoneView,
    PasswordResetView,
)
from django.db.models import prefetch_related_objects
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_POST
from django.views.generic import CreateView, DetailView, FormView, UpdateView

from bank.services.onboarding import KYCError, submit_kyc
from institution.services import get_institution

from .forms import (
    AccountDeactivationForm,
    AccountRegistrationForm,
    AccountUpdateForm,
    CustomAuthenticationForm,
    KYCForm,
    NextOfKinFormSet,
    OTPVerificationForm,
    ProfileUpdateForm,
)
from .models import KYC, OTP, MemberContact, Profile, User
from .services import OTPError, issue_contact_otp, update_profile, verify_contact_otp
from .utils import send_login_alert

logger = logging.getLogger(__name__)


class AccountRegisterView(CreateView):
    """Signs a customer up. Profile creation is handled by the post_save
    signal in signals.py, not here — see AccountsConfig.ready()."""

    model = User
    form_class = AccountRegistrationForm
    template_name = "accounts/register.html"
    success_url = reverse_lazy("accounts:kyc")

    def form_valid(self, form):
        response = super().form_valid(form)
        login(self.request, self.object)
        logger.info("Customer signed up: %s", self.object.pk)
        messages.success(self.request, _("Welcome. Tell us a little about yourself so we can open your account."))
        return response


class AccountLoginView(LoginView):
    template_name = "accounts/login.html"
    authentication_form = CustomAuthenticationForm
    redirect_authenticated_user = True

    def form_valid(self, form):
        response = super().form_valid(form)
        logger.info("Customer logged in: %s", self.request.user.pk)
        send_login_alert(self.request)
        messages.success(
            self.request,
            format_lazy(_("Welcome back, {email}."), email=self.request.user.email),
        )
        return response

    def form_invalid(self, form):
        logger.warning("Failed login attempt for email: %s", form.cleaned_data.get("username", "unknown"))
        return super().form_invalid(form)


class AccountLogoutView(LogoutView):
    next_page = reverse_lazy("accounts:login")

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            logger.info("Customer logged out: %s", request.user.pk)
            messages.info(request, _("You have been logged out."))
        return super().dispatch(request, *args, **kwargs)


class KYCView(LoginRequiredMixin, FormView):
    """The customer's know-your-customer details: a form until they submit, then where the review is."""

    form_class = KYCForm
    template_name = "accounts/kyc.html"
    success_url = reverse_lazy("bank:dashboard")

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and request.user.is_staff:
            return redirect("bank:dashboard")
        self.kyc = KYC.objects.filter(user_id=request.user.pk).first()
        return super().dispatch(request, *args, **kwargs)

    @property
    def editable(self) -> bool:
        return self.kyc is None or self.kyc.status == KYC.Status.CHANGES_REQUESTED

    def get_form_kwargs(self):
        return {**super().get_form_kwargs(), "instance": self.kyc, "profile": self.request.user.profile}

    def get_context_data(self, **kwargs):
        return {**super().get_context_data(**kwargs), "kyc": self.kyc, "editable": self.editable}

    def post(self, request, *args, **kwargs):
        if not self.editable:
            return redirect("accounts:kyc")
        return super().post(request, *args, **kwargs)

    def form_valid(self, form):
        details, contact = form.split()
        try:
            submit_kyc(self.request.user, details=details, contact=contact)
        except KYCError as error:
            messages.error(self.request, str(error))
            return redirect("accounts:kyc")
        messages.success(self.request, _("Thanks. We're checking your details and will let you know here."))
        return super().form_valid(form)


class AccountProfileDetailView(LoginRequiredMixin, DetailView):
    """Read-only view of the logged-in customer's account and profile, in a single query."""

    model = User
    template_name = "profile.html"
    context_object_name = "account"

    def get_object(self, queryset=None):
        account = self.request.user
        prefetch_related_objects([account.profile], "next_of_kin", "contacts")
        return account

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["profile"] = self.object.profile
        otp_id = self.request.GET.get("otp")
        try:
            otp_id = UUID(otp_id) if otp_id else None
        except ValueError:
            otp_id = None
        context["generated_otp"] = OTP.objects.filter(
            pk=otp_id,
            contact__profile=self.object.profile,
            used_at__isnull=True,
            expires_at__gt=timezone.now(),
        ).first() if otp_id else None
        return context


class AccountUpdateView(LoginRequiredMixin, UpdateView):
    """Lets a customer edit their own sign-in details (username and email)."""

    model = User
    form_class = AccountUpdateForm
    template_name = "profile_form.html"
    success_url = reverse_lazy("accounts:profile-detail")

    def get_object(self, queryset=None):
        return self.request.user

    def form_valid(self, form):
        response = super().form_valid(form)
        logger.info("Customer %s updated fields: %s", self.object.pk, form.changed_data)
        messages.success(self.request, _("Your account details have been updated."))
        return response


class ProfileUpdateView(LoginRequiredMixin, UpdateView):
    """Updates a customer's profile and next-of-kin contacts together."""

    model = Profile
    form_class = ProfileUpdateForm
    template_name = "profile_form.html"
    success_url = reverse_lazy("accounts:profile-detail")

    def get_object(self, queryset=None):
        return self.request.user.profile

    def get_formset(self):
        return NextOfKinFormSet(
            data=self.request.POST if self.request.method == "POST" else None,
            instance=self.object,
            prefix="next_of_kin",
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["is_profile_form"] = True
        formset = getattr(self, "next_of_kin_formset", None)
        context["next_of_kin_formset"] = formset if formset is not None else self.get_formset()
        return context

    def form_valid(self, form):
        formset = self.get_formset()
        if not formset.is_valid():
            self.next_of_kin_formset = formset
            return self.form_invalid(form)

        self.object = update_profile(form, formset)

        logger.info("Profile %s updated fields: %s", self.object.pk, form.changed_data)
        messages.success(self.request, _("Your profile has been updated."))
        return redirect(self.get_success_url())


class AccountDeactivateView(LoginRequiredMixin, FormView):
    """Soft-deactivates an account after password confirmation."""

    form_class = AccountDeactivationForm
    template_name = "accounts/account_confirm_delete.html"
    success_url = reverse_lazy("accounts:login")

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["user"] = self.request.user
        return kwargs

    def form_valid(self, form):
        account = self.request.user
        account.deactivate()
        logger.warning("Customer deactivated: %s", account.pk)
        logout(self.request)
        messages.info(self.request, _("Your account has been deactivated."))
        return super().form_valid(form)


class AccountPasswordChangeView(LoginRequiredMixin, PasswordChangeView):
    template_name = "accounts/password_change_form.html"
    success_url = reverse_lazy("accounts:password-change-done")

    def form_valid(self, form):
        response = super().form_valid(form)
        logger.info("Password changed for account: %s", self.request.user.pk)
        messages.success(self.request, _("Your password has been changed."))
        return response


class AccountPasswordChangeDoneView(LoginRequiredMixin, PasswordChangeDoneView):
    template_name = "accounts/password_change_done.html"


class AccountPasswordResetView(PasswordResetView):
    template_name = "accounts/password_reset_form.html"
    email_template_name = "emails/password_reset_email.txt"
    html_email_template_name = "emails/password_reset_email.html"
    subject_template_name = "emails/password_reset_subject.txt"
    success_url = reverse_lazy("accounts:password-reset-done")

    def form_valid(self, form):
        logger.info("Password reset requested for email domain: %s", form.cleaned_data["email"].split("@")[-1])
        self.extra_email_context = {"institution": get_institution()}
        return super().form_valid(form)


class AccountPasswordResetDoneView(PasswordResetDoneView):
    template_name = "accounts/password_reset_done.html"


class AccountPasswordResetConfirmView(PasswordResetConfirmView):
    template_name = "accounts/password_reset_confirm.html"
    success_url = reverse_lazy("accounts:password-reset-complete")

    def form_valid(self, form):
        response = super().form_valid(form)
        logger.info("Password reset completed for account: %s", form.user.pk)
        return response


class AccountPasswordResetCompleteView(PasswordResetCompleteView):
    template_name = "accounts/password_reset_complete.html"


@login_required
@require_POST
def generate_contact_otp(request, contact_id):
    contact = get_object_or_404(MemberContact, pk=contact_id, profile__user=request.user)
    try:
        otp = issue_contact_otp(contact)
    except OTPError as error:
        messages.error(request, str(error))
        return redirect("accounts:profile-detail")
    return redirect(f"{reverse('accounts:profile-detail')}?otp={otp.pk}")


@login_required
@require_POST
def verify_contact(request, contact_id):
    contact = get_object_or_404(MemberContact, pk=contact_id, profile__user=request.user)
    form = OTPVerificationForm(request.POST)
    if not form.is_valid():
        messages.error(request, str(form.errors["code"][0]))
        return redirect("accounts:profile-detail")
    try:
        verify_contact_otp(contact, form.cleaned_data["code"])
    except OTPError as error:
        messages.error(request, str(error))
        otp = contact.otps.filter(used_at__isnull=True, expires_at__gt=timezone.now()).first()
        if otp:
            return redirect(f"{reverse('accounts:profile-detail')}?otp={otp.pk}")
        return redirect("accounts:profile-detail")
    messages.success(request, _("Your contact has been confirmed."))
    return redirect("accounts:profile-detail")


@login_required
@require_POST
def session_keepalive(request):
    """Extends the idle timeout: SESSION_SAVE_EVERY_REQUEST re-saves the session on this request."""
    return HttpResponse(status=204)
