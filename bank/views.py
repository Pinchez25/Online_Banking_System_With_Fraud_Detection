import logging
from datetime import date

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponse, JsonResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse_lazy
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.text import format_lazy
from django.utils.translation import gettext_lazy as _
from django.views import View
from django.views.decorators.http import require_POST
from django.views.generic import FormView, TemplateView
from django.views.generic.list import ListView

from .forms import (
    AccountRequestForm,
    BeneficiaryForm,
    CardRequestForm,
    HistoryFilterForm,
    MandateForm,
    ReversalRequestForm,
    ReversalResponseForm,
    SendMoneyForm,
    TransactionForm,
)
from .mixins import OpenAccountRequiredMixin
from .models import AccountRequest, Notification, ReversalRequest, Transaction
from .services import account_closure, exports, history, joint_accounts, notifications
from .services.account_requests import (
    AccountRequestError,
    cancel_request,
    invitations_for,
    joint_requests_by,
    request_account,
    respond_to_invitation,
)
from .services.bank_accounts import current_account, held_account, request_accounts, select_account
from .services.beneficiaries import (
    BeneficiaryError,
    add_beneficiary,
    beneficiaries_of,
    remember_payee,
    remove_beneficiary,
)
from .services.cards import (
    CardDetailsError,
    CardRequestError,
    cards_of,
    request_card,
    reveal_card_details,
    set_card_state,
)
from .services.dashboard import dashboard_context
from .services.preferences import settings_page_context
from .services.reversals import (
    ReversalError,
    awaiting_answer_from,
    cancel,
    request_reversal,
    requests_involving,
    respond,
)
from .services.statements import build_statement, statement_months
from .services.transactions import (
    DEPOSIT,
    TRANSFER,
    WITHDRAWAL,
    TransactionRequestError,
    limits_table,
    request_transaction,
)

logger = logging.getLogger(__name__)


def _attachment(response, filename: str):
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


class HomeView(LoginRequiredMixin, TemplateView):
    template_name = "dashboard.html"

    def get_context_data(self, **kwargs):
        return {**super().get_context_data(**kwargs),
                **dashboard_context(self.request.user, current_account(self.request))}


class BankAccountsView(LoginRequiredMixin, FormView):
    """The customer's accounts, a form to open another, and joint-account requests and invitations."""

    form_class = AccountRequestForm
    template_name = "bank/accounts.html"
    success_url = reverse_lazy("bank:accounts")

    def get_context_data(self, **kwargs):
        user = self.request.user
        accounts = request_accounts(self.request)
        for account in accounts:
            account.mandate_form = MandateForm(initial={"mandate": account.mandate, "sole_limit": account.sole_limit},
                                               auto_id=f"mandate-{account.number}-%s")
        return {
            **super().get_context_data(**kwargs),
            "accounts": accounts,
            "invitations": invitations_for(user),
            "requests": joint_requests_by(user),
            "payments_to_sign": joint_accounts.waiting_for(user),
            "payments_awaiting": joint_accounts.waiting_on_others(user),
        }

    def form_valid(self, form):
        data = form.cleaned_data
        try:
            outcome = request_account(self.request.user, data["type"], co_holder_email=data["co_holder_email"],
                                      mandate=data["mandate"], sole_limit=data["sole_limit"])
        except AccountRequestError as error:
            form.add_error(None, str(error))
            return self.form_invalid(form)
        if outcome.account_id:
            select_account(self.request, outcome.account_id)
            messages.success(self.request, format_lazy(_("Account {number} is open."), number=outcome.account.number))
        else:
            messages.success(self.request, _("Invitation sent. Once they agree, we'll review the joint account."))
        return super().form_valid(form)


def _account_request_action(request, pk, action, success_message):
    account_request = get_object_or_404(AccountRequest, pk=pk)
    try:
        action(account_request)
    except AccountRequestError as error:
        messages.error(request, str(error))
    else:
        messages.success(request, success_message)
    return redirect("bank:accounts")


@login_required
@require_POST
def respond_to_account_invitation(request, pk):
    accept = request.POST.get("answer") == "accept"
    return _account_request_action(
        request, pk, lambda r: respond_to_invitation(r, request.user, accept=accept),
        _("You agreed. We'll review the joint account and let you both know.") if accept
        else _("Invitation declined."))


@login_required
@require_POST
def cancel_account_request(request, pk):
    return _account_request_action(request, pk, lambda r: cancel_request(r, request.user), _("Request cancelled."))


def _joint_action(request, action, success_message):
    try:
        action()
    except (joint_accounts.JointAccountError, TransactionRequestError) as error:
        messages.error(request, getattr(error, "message", str(error)))
    else:
        messages.success(request, success_message)
    return redirect("bank:accounts")


@login_required
@require_POST
def change_account_mandate(request, pk):
    account = held_account(request.user, pk)
    form = MandateForm(request.POST)
    if not form.is_valid():
        messages.error(request, " ".join(error for errors in form.errors.values() for error in errors))
        return redirect("bank:accounts")
    try:
        applied = joint_accounts.change_mandate(account, request.user, **form.cleaned_data)
    except joint_accounts.JointAccountError as error:
        messages.error(request, str(error))
    else:
        messages.success(request, _("Signing mandate changed.") if applied
                         else _("We've asked the other holder to agree to the change."))
    return redirect("bank:accounts")


@login_required
@require_POST
def answer_account_mandate(request, pk):
    accept = request.POST.get("answer") == "accept"
    account = held_account(request.user, pk)
    return _joint_action(request, lambda: joint_accounts.answer_mandate_change(account, request.user, accept=accept),
                         _("Signing mandate changed.") if accept else _("The signing mandate stays as it was."))


@login_required
@require_POST
def close_account(request, pk):
    account = held_account(request.user, pk)
    try:
        closed = account_closure.request_closure(account, request.user)
    except account_closure.AccountClosureError as error:
        messages.error(request, str(error))
    else:
        messages.success(request, format_lazy(_("Account {number} is closed."), number=account.number) if closed
                         else _("We've asked the other holder to agree to close the account."))
    return redirect("bank:accounts")


@login_required
@require_POST
def answer_account_closure(request, pk):
    accept = request.POST.get("answer") == "accept"
    account = held_account(request.user, pk)
    try:
        account_closure.answer_closure(account, request.user, accept=accept)
    except account_closure.AccountClosureError as error:
        messages.error(request, str(error))
    else:
        messages.success(request, format_lazy(_("Account {number} is closed."), number=account.number) if accept
                         else _("The account stays open."))
    return redirect("bank:accounts")


@login_required
@require_POST
def co_sign_transaction(request, pk):
    txn = get_object_or_404(Transaction, pk=pk)
    if request.POST.get("answer") == "approve":
        return _joint_action(request, lambda: joint_accounts.co_sign(txn, request.user),
                             _("Approved. The payment goes on to screening and the bank's approval."))
    return _joint_action(request, lambda: joint_accounts.decline(txn, request.user), _("Payment declined."))


@login_required
@require_POST
def cancel_transaction(request, pk):
    txn = get_object_or_404(Transaction, pk=pk)
    return _joint_action(request, lambda: joint_accounts.cancel(txn, request.user), _("Payment cancelled."))


@login_required
@require_POST
def switch_account(request):
    """Make another of the customer's accounts the one their pages work on."""
    account = select_account(request, request.POST.get("account"))
    messages.info(request, format_lazy(_("Showing {account}."), account=account))
    target = request.POST.get("next", "")
    if not url_has_allowed_host_and_scheme(target, allowed_hosts={request.get_host()},
                                           require_https=request.is_secure()):
        target = reverse_lazy("bank:dashboard")
    return redirect(target)


class NotificationCentreView(LoginRequiredMixin, ListView):
    template_name = "bank/notification_centre.html"
    context_object_name = "notifications"
    paginate_by = 25

    def get_queryset(self):
        self.kind = notifications.kind_or_all(self.request.GET.get("kind"))
        return Notification.objects.for_recipient(self.request.user.pk).of_kind(self.kind)

    def get_context_data(self, **kwargs):
        return super().get_context_data(active_notification_kind=self.kind, **kwargs)


def _after_marking_read(request):
    """The drawer asks for JSON and stays where it is: it gets the unread notifications left. The
    notification centre gets itself again."""
    if "application/json" in request.headers.get("Accept", ""):
        return JsonResponse(notifications.notification_snapshot(request.user.pk))
    return redirect("bank:notification-centre")


@login_required
@require_POST
def mark_notification_read(request, pk):
    notifications.mark_read(get_object_or_404(Notification.objects.for_recipient(request.user.pk), pk=pk))
    return _after_marking_read(request)


@login_required
@require_POST
def mark_all_notifications_read(request):
    notifications.mark_all_read(request.user.pk, kind=notifications.kind_or_all(request.POST.get("kind")))
    return _after_marking_read(request)


class TransactionRequestView(LoginRequiredMixin, FormView):
    """One view for every money movement; subclasses only declare what differs."""

    template_name = "bank/create_transaction.html"
    success_url = reverse_lazy("bank:dashboard")
    form_class = TransactionForm
    transaction_type: str
    title: str

    def get_form_kwargs(self):
        return {**super().get_form_kwargs(), "user": self.request.user, "current": current_account(self.request)}

    def get_context_data(self, **kwargs):
        return super().get_context_data(title=self.title, **kwargs)

    def form_valid(self, form):
        recipient = form.cleaned_data.get("recipient")
        try:
            txn = request_transaction(
                account=form.cleaned_data["account"],
                txn_type=self.transaction_type,
                amount=form.cleaned_data["amount"],
                recipient=recipient,
                request_key=form.cleaned_data["request_key"],
                requested_by=self.request.user,
            )
        except TransactionRequestError as error:
            logger.info("%s request rejected for account %s: %s", self.title, self.request.user.pk, error)
            form.add_error(error.field, error.message)
            return self.form_invalid(form)

        if recipient:
            remember_payee(owner=self.request.user, recipient=recipient,
                           save=bool(form.cleaned_data.get("save_beneficiary")))
        waiting = txn.status == Transaction.Status.AWAITING_CO_HOLDER
        messages.success(
            self.request,
            format_lazy(
                _("{title} request {transaction_id} needs the account's other holder to approve it. We've asked "
                  "them.") if waiting else
                _("{title} request {transaction_id} received. It is being screened and will then go for approval."),
                title=self.title,
                transaction_id=txn.transaction_id,
            ),
        )
        return super().form_valid(form)

    def form_invalid(self, form):
        messages.error(self.request, format_lazy(_("{title} could not be submitted."), title=self.title))
        return super().form_invalid(form)


class DepositMoneyView(TransactionRequestView):
    transaction_type, title = DEPOSIT, "Deposit"


class WithdrawMoneyView(TransactionRequestView):
    transaction_type, title = WITHDRAWAL, "Withdrawal"


class SendMoneyView(TransactionRequestView):
    transaction_type, title = TRANSFER, "Transfer"
    form_class = SendMoneyForm


def _filtered_history(request):
    """The filter form, the selected account and its transactions narrowed by the form."""
    form = HistoryFilterForm(request.GET or None)
    account = current_account(request)
    return form, account, history.filtered_for(account, form.filters)


class TransactionListView(LoginRequiredMixin, ListView):
    template_name = "bank/transactions.html"
    paginate_by = settings.TRANSACTIONS_PER_PAGE

    def get_queryset(self):
        self.filter_form, self.account, queryset = _filtered_history(self.request)
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        query = self.request.GET.copy()
        query.pop("page", None)
        context.update(
            filter_form=self.filter_form,
            rows=[history.to_row(txn, self.account.pk) for txn in context["object_list"]],
            querystring=query.urlencode(),
        )
        return context


class TransactionExportView(LoginRequiredMixin, View):
    def get(self, request, fmt):
        form, account, queryset = _filtered_history(request)
        stamp = timezone.now().strftime("%Y%m%d")
        if fmt == "csv":
            lines = exports.history_csv(queryset, account.pk if account else None)
            return _attachment(StreamingHttpResponse(lines, content_type="text/csv; charset=utf-8"),
                               f"transactions-{stamp}.csv")
        pdf = exports.history_pdf(queryset, user=request.user, account=account, filters=form.described_filters())
        return _attachment(HttpResponse(pdf, content_type="application/pdf"), f"transactions-{stamp}.pdf")


class StatementListView(LoginRequiredMixin, TemplateView):
    template_name = "bank/statements.html"

    def get_context_data(self, **kwargs):
        account = current_account(self.request)
        months = statement_months(account) if account else []
        return super().get_context_data(months=[date(year, month, 1) for year, month in months], **kwargs)


class StatementDownloadView(LoginRequiredMixin, View):
    def get(self, request, year, month):
        account = current_account(request)
        if account is None or (year, month) not in statement_months(account):
            raise Http404("No statement for this month.")
        pdf = exports.statement_pdf(build_statement(account, year, month), user=request.user, account=account)
        return _attachment(HttpResponse(pdf, content_type="application/pdf"), f"statement-{year}-{month:02d}.pdf")


class CardListView(LoginRequiredMixin, FormView):
    """The customer's cards, and a form to get a virtual card on one of their accounts. Blocked
    customers still see and freeze their cards."""

    template_name = "bank/cards.html"
    form_class = CardRequestForm
    success_url = reverse_lazy("bank:cards")

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and not request_accounts(request):
            messages.info(request, _("Cards are available once your account is open."))
            return redirect("bank:dashboard")
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        return {**super().get_form_kwargs(), "user": self.request.user}

    def get_context_data(self, **kwargs):
        return super().get_context_data(cards=cards_of(self.request.user),
                                        details_visible_seconds=settings.CARD_DETAILS["VISIBLE_SECONDS"], **kwargs)

    def form_valid(self, form):
        try:
            card = request_card(owner=self.request.user, account_id=form.cleaned_data["account"].pk)
        except CardRequestError as error:
            form.add_error(None, str(error))
            return self.form_invalid(form)
        messages.success(self.request, format_lazy(_("Your virtual card {number} is ready."), number=card.masked_number))
        return super().form_valid(form)


@login_required
@require_POST
def card_details(request, pk):
    """The full card details as JSON, fetched on demand so they never sit in a page or its history."""
    try:
        details = reveal_card_details(owner=request.user, card_id=pk, password=request.POST.get("password", ""),
                                      ip_address=request.META.get("REMOTE_ADDR"))
    except CardDetailsError as error:
        return JsonResponse({"error": error.message}, status=error.status)
    return JsonResponse({"number": details.number, "expiry": details.expiry, "holder": details.holder})


@login_required
@require_POST
def card_action(request, pk, action):
    card = set_card_state(owner=request.user, card_id=pk, action=action)
    messages.success(
        request,
        format_lazy(
            _("Card {number} is {status}."),
            number=card.masked_number,
            status=card.get_status_display().lower(),
        ),
    )
    return redirect("bank:cards")


class BeneficiaryListView(OpenAccountRequiredMixin, FormView):
    template_name = "bank/beneficiaries.html"
    form_class = BeneficiaryForm
    success_url = reverse_lazy("bank:beneficiaries")

    def get_context_data(self, **kwargs):
        return super().get_context_data(beneficiaries=beneficiaries_of(self.request.user), **kwargs)

    def form_valid(self, form):
        try:
            beneficiary = add_beneficiary(owner=self.request.user, **form.cleaned_data)
        except BeneficiaryError as error:
            form.add_error("account_number", str(error))
            return self.form_invalid(form)
        messages.success(
            self.request,
            format_lazy(_("{nickname} was added to your beneficiaries."), nickname=beneficiary.nickname),
        )
        return super().form_valid(form)


@login_required
@require_POST
def delete_beneficiary(request, pk):
    if remove_beneficiary(owner=request.user, beneficiary_id=pk):
        messages.success(request, _("Beneficiary removed."))
    return redirect("bank:beneficiaries")


class ReversalListView(LoginRequiredMixin, FormView):
    template_name = "bank/reversals.html"
    form_class = ReversalRequestForm
    success_url = reverse_lazy("bank:reversals")

    def get_form_kwargs(self):
        return {**super().get_form_kwargs(), "account": current_account(self.request)}

    def get_context_data(self, **kwargs):
        account = current_account(self.request)
        none = ReversalRequest.objects.none()
        return super().get_context_data(
            awaiting_answer=awaiting_answer_from(account.pk) if account else none,
            cases=(requests_involving(account.pk) if account else none)[:50],
            policy=settings.REVERSALS,
            response_form=ReversalResponseForm(),
            **kwargs,
        )

    def form_valid(self, form):
        try:
            case = request_reversal(form.cleaned_data["original"], requested_by=self.request.user,
                                    reason=form.cleaned_data["reason"], details=form.cleaned_data["details"])
        except ReversalError as error:
            form.add_error(None, str(error))
            return self.form_invalid(form)
        messages.success(self.request, format_lazy(
            _("Reversal request {reference} sent. The recipient has been asked to return the money."),
            reference=case.reference))
        return super().form_valid(form)


def _own_case(request, pk) -> ReversalRequest:
    account = current_account(request)
    if account is None:
        raise Http404("No such reversal request.")
    return get_object_or_404(requests_involving(account.pk), pk=pk)


def _reversal_action(request, action, success_message):
    """Run a reversal operation and turn its refusal into a message."""
    try:
        action()
    except (ReversalError, PermissionDenied) as error:
        messages.error(request, str(error))
    else:
        messages.success(request, success_message)
    return redirect("bank:reversals")


@login_required
@require_POST
def answer_reversal(request, pk):
    case = _own_case(request, pk)
    form = ReversalResponseForm(request.POST)
    if not form.is_valid():
        for errors in form.errors.values():
            for error in errors:
                messages.error(request, error)
        return redirect("bank:reversals")
    agree = form.cleaned_data["decision"] == "agree"
    success_message = (
        _("The money has been returned.")
        if agree
        else _("Thanks. The bank will review the request; the money stays on hold until then.")
    )
    return _reversal_action(
        request,
        lambda: respond(case, responder=request.user, agree=agree, note=form.cleaned_data["note"]),
        success_message,
    )


@login_required
@require_POST
def withdraw_reversal(request, pk):
    return _reversal_action(
        request,
        lambda: cancel(_own_case(request, pk), cancelled_by=request.user),
        _("Reversal request withdrawn."),
    )


class InfoPageView(TemplateView):
    def get_template_names(self):
        return [f"bank/info/{self.kwargs['page']}.html"]

    def get_context_data(self, **kwargs):
        return super().get_context_data(
            limits=limits_table(), loans=settings.LOANS, loan_rate_percent=float(settings.LOANS["ANNUAL_RATE"]) * 100,
            idle_minutes=settings.SESSION_IDLE_TIMEOUT_SECONDS // 60, **kwargs)


@login_required
def settings_view(request):
    if request.method == "POST":
        messages.success(request, _("Your preferences have been saved."))
        return redirect("bank:settings")
    return render(request, "settings.html", settings_page_context())
