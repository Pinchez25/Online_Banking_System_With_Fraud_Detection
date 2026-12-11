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

from institution.services import format_money

from . import ledger
from .forms import (
    AccountRequestForm,
    BeneficiaryForm,
    CardRequestForm,
    HistoryFilterForm,
    ReversalRequestForm,
    ReversalResponseForm,
    SendMoneyForm,
    TransactionForm,
)
from .models import AccountRequest, Beneficiary, Card, Notification, ReversalRequest, Transaction
from .services import documents, history
from .services.account_requests import AccountRequestError, cancel_request, request_account, respond_to_invitation
from .services.bank_accounts import current_account, request_accounts, select_account
from .services.beneficiaries import BeneficiaryError, add_beneficiary, mark_used, payee_name, remove_beneficiary
from .services.cards import CardDetailsError, CardRequestError, request_card, reveal_card_details, set_card_state
from .services.dashboard import dashboard_context
from .services.notifications import publish_notification_snapshot
from .services.reversals import ReversalError, cancel, request_reversal, requests_involving, respond
from .services.statements import build_statement, statement_months
from .services.transactions import (
    DEPOSIT,
    TRANSFER,
    WITHDRAWAL,
    TransactionRequestError,
    request_transaction,
)

logger = logging.getLogger(__name__)


class OpenAccountRequiredMixin(LoginRequiredMixin):
    """Pages that only make sense with an open bank account that money may leave."""

    def dispatch(self, request, *args, **kwargs):
        account = current_account(request) if request.user.is_authenticated else None
        if request.user.is_authenticated and not (account and account.can_transact):
            messages.info(request, _("This is available once your account is open and in good standing."))
            return redirect("bank:dashboard")
        return super().dispatch(request, *args, **kwargs)


def _selected_kind(params) -> str:
    kind = params.get("kind")
    return kind if kind in Notification.Kind.values else ""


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
        requests = AccountRequest.objects.select_related("requested_by", "co_holder", "account")
        return {
            **super().get_context_data(**kwargs),
            "accounts": request_accounts(self.request),
            "invitations": requests.filter(co_holder=user, status=AccountRequest.Status.AWAITING_CO_HOLDER),
            "requests": requests.filter(requested_by=user).exclude(co_holder=None)[:10],
        }

    def form_valid(self, form):
        data = form.cleaned_data
        try:
            outcome = request_account(self.request.user, data["type"], co_holder_email=data["co_holder_email"])
        except AccountRequestError as error:
            form.add_error(None, str(error))
            return self.form_invalid(form)
        if outcome.account_id:
            select_account(self.request, outcome.account_id)
            messages.success(self.request, format_lazy(_("Account {number} is open."), number=outcome.account.number))
        else:
            messages.success(self.request, _("Invitation sent. Once they agree, we'll review the joint account."))
        return super().form_valid(form)


def _account_request_action(request, pk, act, done):
    account_request = get_object_or_404(AccountRequest, pk=pk)
    try:
        act(account_request)
    except AccountRequestError as error:
        messages.error(request, str(error))
    else:
        messages.success(request, done)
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
        queryset = Notification.objects.filter(recipient_id=self.request.user.pk)
        if kind := _selected_kind(self.request.GET):
            queryset = queryset.filter(kind=kind)
        return queryset

    def get_context_data(self, **kwargs):
        return super().get_context_data(active_notification_kind=_selected_kind(self.request.GET), **kwargs)


@login_required
@require_POST
def mark_notification_read(request, pk):
    notification = get_object_or_404(Notification, pk=pk, recipient_id=request.user.pk)
    if notification.read_at is None:
        notification.read_at = timezone.now()
        notification.save(update_fields=["read_at"])
        publish_notification_snapshot(request.user.pk)
    return redirect("bank:notification-centre")


@login_required
@require_POST
def mark_all_notifications_read(request):
    queryset = Notification.objects.filter(recipient_id=request.user.pk, read_at__isnull=True)
    if kind := _selected_kind(request.POST):
        queryset = queryset.filter(kind=kind)
    queryset.update(read_at=timezone.now())
    publish_notification_snapshot(request.user.pk)
    return redirect("bank:notification-centre")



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
            )
        except TransactionRequestError as error:
            logger.info("%s request rejected for account %s: %s", self.title, self.request.user.pk, error)
            form.add_error(error.field, error.message)
            return self.form_invalid(form)

        if recipient:
            if form.cleaned_data.get("save_beneficiary"):
                try:
                    add_beneficiary(owner=self.request.user, account_number=recipient.number,
                                    nickname=payee_name(recipient))
                except BeneficiaryError:
                    pass
            mark_used(owner_id=self.request.user.pk, recipient_id=recipient.pk)
        messages.success(
            self.request,
            format_lazy(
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
    form = HistoryFilterForm(request.GET or None)
    account = current_account(request)
    queryset = history.transactions_for(account.pk) if account else Transaction.objects.none()
    return form, history.apply_filters(queryset, **form.filters)


class TransactionListView(LoginRequiredMixin, ListView):
    template_name = "bank/transactions.html"
    paginate_by = settings.TRANSACTIONS_PER_PAGE

    def get_queryset(self):
        self.filter_form, queryset = _filtered_history(self.request)
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        query = self.request.GET.copy()
        query.pop("page", None)
        context.update(
            filter_form=self.filter_form,
            rows=[history.to_row(txn, current_account(self.request).pk) for txn in context["object_list"]],
            querystring=query.urlencode(),
        )
        return context


class TransactionExportView(LoginRequiredMixin, View):
    def get(self, request, fmt):
        form, queryset = _filtered_history(request)
        stamp = timezone.now().strftime("%Y%m%d")
        account = current_account(request)
        account_id = account.pk if account else None
        if fmt == "csv":
            lines = documents.csv_lines(history.EXPORT_HEADERS,
                                        (row.export_cells() for row in history.rows(queryset, account_id)))
            response = StreamingHttpResponse(lines, content_type="text/csv; charset=utf-8")
            response["Content-Disposition"] = f'attachment; filename="transactions-{stamp}.csv"'
            return response

        limit = settings.EXPORT_PDF_MAX_ROWS
        rows = [row.export_cells() for row in history.rows(queryset[: limit + 1], account_id)]
        note = (f"Showing the {limit:,} most recent matching transactions. Narrow the date range to export the rest."
                if len(rows) > limit else "")
        pdf = documents.render_pdf(
            title="Transaction history",
            details=[("Account holder", request.user.get_full_name() or request.user.username),
                     ("Account number", account.number if account else "Not yet assigned"),
                     ("Filters", ", ".join(f"{form.fields[k].label}: {v}" for k, v in form.filters.items()) or "None")],
            headers=history.EXPORT_HEADERS, rows=rows[:limit], numeric_columns=(5,),
            col_widths=(32, 28, 90, 35, 35, 37), note=note,
        )
        response = HttpResponse(pdf, content_type="application/pdf")
        response["Content-Disposition"] = f'attachment; filename="transactions-{stamp}.pdf"'
        return response


class StatementListView(LoginRequiredMixin, TemplateView):
    template_name = "bank/statements.html"

    def get_context_data(self, **kwargs):
        account = current_account(self.request)
        months = statement_months(account) if account else []
        return super().get_context_data(months=[date(year, month, 1) for year, month in months], **kwargs)


class StatementDownloadView(LoginRequiredMixin, View):
    STATEMENT_HEADERS = ("Date", "Reference", "Description", "Money out", "Money in", "Balance")

    def get(self, request, year, month):
        account = current_account(request)
        if account is None or (year, month) not in statement_months(account):
            raise Http404("No statement for this month.")
        statement = build_statement(account, year, month)
        rows = [
            (line.row.date.strftime("%d %b %Y"), line.row.reference, line.row.description,
             f"{line.row.amount:,.2f}" if line.row.direction == ledger.DEBIT else "",
             f"{line.row.amount:,.2f}" if line.row.direction == ledger.CREDIT else "",
             f"{line.balance:,.2f}")
            for line in statement.lines
        ]
        pdf = documents.render_pdf(
            title=f"Statement · {statement.label}",
            details=[("Account holder", request.user.get_full_name() or request.user.username),
                     ("Account number", account.number),
                     ("Opening balance", f"{format_money(statement.opening_balance)}"),
                     ("Money in", f"{format_money(statement.money_in)}"),
                     ("Money out", f"{format_money(statement.money_out)}"),
                     ("Closing balance", f"{format_money(statement.closing_balance)}")],
            headers=self.STATEMENT_HEADERS, rows=rows, numeric_columns=(3, 4, 5),
            col_widths=(30, 30, 97, 35, 35, 40),
            note="" if rows else "No completed transactions in this period.",
        )
        response = HttpResponse(pdf, content_type="application/pdf")
        response["Content-Disposition"] = f'attachment; filename="statement-{year}-{month:02d}.pdf"'
        return response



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
        cards = (Card.objects.filter(holder_id=self.request.user.pk).select_related("account", "holder")
                 .order_by("status", "-issued_at"))
        return super().get_context_data(cards=cards, details_visible_seconds=settings.CARD_DETAILS["VISIBLE_SECONDS"],
                                        **kwargs)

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
        beneficiaries = (Beneficiary.objects.filter(owner_id=self.request.user.pk)
                         .select_related("recipient").only("nickname", "last_used_at", "recipient__number"))
        return super().get_context_data(beneficiaries=beneficiaries, **kwargs)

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
        cases = requests_involving(account.pk) if account else ReversalRequest.objects.none()
        return super().get_context_data(
            awaiting_answer=cases.filter(status=ReversalRequest.Status.AWAITING_RECIPIENT,
                                         original__recipient_id=account.pk if account else None)
            .order_by("respond_by"),
            cases=cases[:50],
            policy=settings.REVERSALS,
            response_form=ReversalResponseForm(),
            **kwargs,
        )

    def form_valid(self, form):
        account = current_account(self.request)
        if not (account and account.can_transact):
            messages.error(self.request, _("Your account must be open and in good standing to ask for a reversal."))
            return redirect("bank:reversals")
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
    try:
        respond(case, responder=request.user, agree=agree, note=form.cleaned_data["note"])
    except (ReversalError, PermissionDenied) as error:
        messages.error(request, str(error))
    else:
        messages.success(request, _("The money has been returned.") if agree
                         else _("Thanks. The bank will review the request; the money stays on hold until then."))
    return redirect("bank:reversals")


@login_required
@require_POST
def withdraw_reversal(request, pk):
    try:
        cancel(_own_case(request, pk), cancelled_by=request.user)
    except (ReversalError, PermissionDenied) as error:
        messages.error(request, str(error))
    else:
        messages.success(request, _("Reversal request withdrawn."))
    return redirect("bank:reversals")


class InfoPageView(TemplateView):
    def get_template_names(self):
        return [f"bank/info/{self.kwargs['page']}.html"]

    def get_context_data(self, **kwargs):
        limits = [(label, *settings.TRANSACTION_LIMITS[code]) for code, label in
                  ((DEPOSIT, "Deposit"), (WITHDRAWAL, "Withdrawal"), (TRANSFER, "Transfer"))]
        return super().get_context_data(
            limits=limits, loans=settings.LOANS, loan_rate_percent=float(settings.LOANS["ANNUAL_RATE"]) * 100,
            idle_minutes=settings.SESSION_IDLE_TIMEOUT_SECONDS // 60, **kwargs)


SETTINGS_CONTEXT = {
    "notification_settings": [
        {"label": _("Transaction alerts"), "hint": _("Get notified for every debit or credit"), "enabled": True},
        {
            "label": _("Low balance warnings"),
            "enabled": True,
            "hint": format_lazy(
                _("Alert when balance drops below {amount}"),
                amount=format_money(5000, places=0),
            ),
        },
        {"label": _("Marketing emails"), "hint": _("Product news, offers and surveys"), "enabled": False},
        {"label": _("SMS notifications"), "hint": _("Mirror alerts to your registered phone number"), "enabled": True},
    ],
    "security": {"password_changed": _("N/A"), "two_factor_enabled": False, "biometric_enabled": False},
    "preferences": {"currency": settings.BANK_CURRENCY, "statement_delivery": "Email"},
}


@login_required
def settings_view(request):
    if request.method == "POST":
        messages.success(request, _("Your preferences have been saved."))
        return redirect("bank:settings")
    return render(request, "settings.html", SETTINGS_CONTEXT)
