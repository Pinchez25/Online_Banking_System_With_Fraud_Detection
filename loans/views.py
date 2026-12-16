from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect
from django.utils.text import format_lazy
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_POST
from django.views.generic import TemplateView

from bank.mixins import OpenAccountRequiredMixin
from bank.services.bank_accounts import current_account
from institution.services import format_money
from loans.forms import LoanApplicationForm, RepaymentForm
from loans.models import Loan
from loans.services import (
    LoanError,
    annual_rate,
    apply_for_loan,
    cancel_loan_application,
    co_sign_loan,
    decline_loan,
    loans_of,
    loans_waiting_for,
    next_due_date,
    repay_loan,
)


class LoanView(OpenAccountRequiredMixin, TemplateView):
    template_name = "loans/loans.html"
    forms = {"apply": LoanApplicationForm, "repay": RepaymentForm}

    def get_context_data(self, **kwargs):
        loans = loans_of(current_account(self.request).pk)
        current = next((loan for loan in loans if loan.status in Loan.OPEN_STATUSES), None)
        if current and current.status == Loan.Status.ACTIVE:
            kwargs.setdefault("repay_form", RepaymentForm(initial={"amount": current.next_payment}))
        return super().get_context_data(
            loans=loans, current=current, due=next_due_date(current) if current else None,
            waiting_for_you=loans_waiting_for(self.request.user),
            apply_form=kwargs.pop("apply_form", LoanApplicationForm()),
            annual_rate_percent=annual_rate() * 100, limits=settings.LOANS, **kwargs,
        )

    def post(self, request):
        action = request.POST.get("action")
        if action not in self.forms:
            return redirect("loans:index")
        form = self.forms[action](request.POST)
        if form.is_valid():
            handle = self._apply if action == "apply" else self._repay
            try:
                messages.success(request, handle(form))
                return redirect("loans:index")
            except LoanError as error:
                form.add_error(error.field if error.field in form.fields else None, error.message)
        return self.render_to_response(self.get_context_data(**{f"{action}_form": form}))

    def _apply(self, form):
        loan = apply_for_loan(account=current_account(self.request), applied_by=self.request.user,
                              **form.cleaned_data)
        if loan.status == Loan.Status.AWAITING_CO_HOLDER:
            return _("You'd both owe this loan, so we've asked the account's other holder to agree first.")
        return _("Your loan application was submitted for review.")

    def _repay(self, form):
        loan = repay_loan(account=current_account(self.request), loan_id=self.request.POST.get("loan"),
                          **form.cleaned_data)
        if loan.status == Loan.Status.REPAID:
            return _("Loan fully repaid. Thank you!")
        return format_lazy(_("Payment received. Outstanding: {amount}."), amount=format_money(loan.outstanding))


def _answer(request, action, success_message):
    try:
        action()
    except LoanError as error:
        messages.error(request, error.message)
    else:
        messages.success(request, success_message)
    return redirect("loans:index")


@login_required
@require_POST
def answer_application(request, pk):
    """The other holder of a joint account agrees to or declines a loan application on it."""
    loan = get_object_or_404(Loan, pk=pk)
    if request.POST.get("answer") == "agree":
        return _answer(request, lambda: co_sign_loan(loan, request.user),
                       _("You agreed. The application has gone to the bank for review."))
    return _answer(request, lambda: decline_loan(loan, request.user), _("Loan application declined."))


@login_required
@require_POST
def cancel_application(request, pk):
    loan = get_object_or_404(Loan, pk=pk)
    return _answer(request, lambda: cancel_loan_application(loan, request.user), _("Loan application cancelled."))
