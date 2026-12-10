from django import forms
from django.conf import settings
from django.utils.text import format_lazy
from django.utils.translation import gettext_lazy as _

from bank.forms import RequestKeyForm


class LoanApplicationForm(forms.Form):
    principal = forms.DecimalField(
        label=format_lazy(_("Amount ({currency})"), currency=settings.BANK_CURRENCY), max_digits=12, decimal_places=2,
        min_value=settings.LOANS["MIN_AMOUNT"], max_value=settings.LOANS["MAX_AMOUNT"],
        widget=forms.NumberInput(attrs={"step": "100", "placeholder": _("e.g. 50000")}),
    )
    term_months = forms.TypedChoiceField(
        label=_("Term"), coerce=int,
        choices=[(t, format_lazy(_("{months} months"), months=t)) for t in settings.LOANS["TERMS_MONTHS"]],
    )
    purpose = forms.CharField(label=_("Purpose"), max_length=200,
                              widget=forms.TextInput(attrs={"placeholder": _("e.g. School fees")}))


class RepaymentForm(RequestKeyForm):
    amount = forms.DecimalField(label=format_lazy(_("Amount ({currency})"), currency=settings.BANK_CURRENCY),
                                max_digits=12, decimal_places=2, min_value=1,
                                widget=forms.NumberInput(attrs={"step": "0.01"}))
