import uuid

from django import forms
from django.db.models import Exists, OuterRef
from django.utils.translation import gettext_lazy as _

from bank.ledger import TransactionType
from bank.models import BankAccount, Card, ReversalRequest, Transaction
from bank.products import Mandate
from bank.services.bank_accounts import accounts_of
from bank.services.beneficiaries import BeneficiaryError, find_payee, payee_name
from bank.services.reversals import reversible_transfers
from institution.services import format_money


class RequestKeyForm(forms.Form):
    request_key = forms.UUIDField(required=False, initial=uuid.uuid4, widget=forms.HiddenInput)

    def clean(self):
        cleaned = super().clean()
        if not cleaned.get("request_key"):
            raise forms.ValidationError(_("This form has expired. Reload the page and try again."))
        return cleaned


class TransactionForm(RequestKeyForm):
    """Shape-only validation; business limits live in bank.services.transactions."""

    account = forms.ModelChoiceField(queryset=BankAccount.objects.none(), label=_("Account"), empty_label=None)
    amount = forms.DecimalField(
        label=_("Amount"),
        max_digits=12, decimal_places=2, min_value=0.01,
        widget=forms.NumberInput(attrs={"placeholder": _("0.00"), "step": "0.01"}),
    )

    def __init__(self, *args, user, current=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["account"].queryset = accounts_of(user).open()
        if current is not None:
            self.fields["account"].initial = current.pk


class AccountNumberField(forms.CharField):
    def __init__(self, **kwargs):
        super().__init__(max_length=14, widget=forms.TextInput(attrs={"placeholder": _("e.g. 012345678901"),
                                                                      "inputmode": "numeric"}), **kwargs)


class SendMoneyForm(TransactionForm):
    recipient = AccountNumberField(label=_("Recipient account number"))
    save_beneficiary = forms.BooleanField(label=_("Save as a beneficiary"), required=False)
    field_order = ["account", "recipient", "amount", "save_beneficiary"]

    def clean_recipient(self):
        try:
            return find_payee(self.cleaned_data["recipient"])
        except BeneficiaryError as error:
            raise forms.ValidationError(str(error)) from None


class BeneficiaryForm(forms.Form):
    account_number = AccountNumberField(label=_("Account number"))
    nickname = forms.CharField(max_length=60, label=_("Nickname"),
                               widget=forms.TextInput(attrs={"placeholder": _("e.g. Mum, Landlord")}))


class HistoryFilterForm(forms.Form):
    q = forms.CharField(label=_("Reference"), required=False, max_length=20,
                        widget=forms.TextInput(attrs={"placeholder": _("Reference"), "type": "search"}))
    type = forms.ChoiceField(label=_("Type"), required=False, choices=[("", _("All types")), *TransactionType.choices])
    status = forms.ChoiceField(label=_("Status"), required=False,
                               choices=[("", _("All statuses")), *Transaction.Status.choices])
    date_from = forms.DateField(label=_("From"), required=False, widget=forms.DateInput(attrs={"type": "date"}))
    date_to = forms.DateField(label=_("To"), required=False, widget=forms.DateInput(attrs={"type": "date"}))

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("date_from") and cleaned.get("date_to") and cleaned["date_from"] > cleaned["date_to"]:
            raise forms.ValidationError(_("The start date must be before the end date."))
        return cleaned

    @property
    def filters(self) -> dict:
        """Valid filters only; an invalid form filters nothing."""
        return {k: v for k, v in self.cleaned_data.items() if v} if self.is_valid() else {}

    def described_filters(self) -> list[tuple[str, str]]:
        """The applied filters as (label, value) pairs, for documents."""
        return [(self.fields[name].label, value) for name, value in self.filters.items()]


class TransferChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, txn):
        return (f"{txn.transaction_id} · {format_money(txn.amount)} to {payee_name(txn.recipient)} · "
                f"{txn.approved_at:%d %b %Y}")


class ReversalRequestForm(forms.Form):
    original = TransferChoiceField(queryset=Transaction.objects.none(), label=_("Payment"),
                                   empty_label=_("Choose a transfer"))
    reason = forms.ChoiceField(label=_("What went wrong?"), choices=ReversalRequest.customer_reasons)
    details = forms.CharField(label=_("Details"), max_length=500,
                              widget=forms.Textarea(attrs={"rows": 3, "placeholder": _(
                                  "e.g. I typed the account number wrong; it was meant for my landlord.")}))

    def __init__(self, *args, account, **kwargs):
        super().__init__(*args, **kwargs)
        if account is not None:
            self.fields["original"].queryset = reversible_transfers(account.pk)


class ReversalResponseForm(forms.Form):
    decision = forms.ChoiceField(choices=[("agree", _("Return the money")), ("dispute", _("Dispute"))])
    note = forms.CharField(label=_("Why should you keep it?"), max_length=500, required=False,
                           widget=forms.Textarea(attrs={"rows": 2}))

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("decision") == "dispute" and not (cleaned.get("note") or "").strip():
            self.add_error("note", _("Tell the bank why you are keeping the money."))
        return cleaned


class MandateForm(forms.Form):
    """Who signs for withdrawals and transfers from a joint account."""

    mandate = forms.ChoiceField(label=_("Who signs for payments"), choices=Mandate.choices,
                                widget=forms.RadioSelect, initial=Mandate.EITHER)
    sole_limit = forms.DecimalField(label=_("Most either of you may move alone"), required=False, min_value=1,
                                    max_digits=12, decimal_places=2,
                                    widget=forms.NumberInput(attrs={"placeholder": _("e.g. 20000"), "step": "1"}))

    def clean(self):
        data = super().clean()
        if data.get("mandate") != Mandate.LIMIT:
            data["sole_limit"] = None
        elif not data.get("sole_limit") and "sole_limit" not in self.errors:
            self.add_error("sole_limit", _("Enter the most either of you may move alone."))
        return data


class AccountRequestForm(MandateForm):
    type = forms.ChoiceField(label=_("Account type"), choices=BankAccount.Type.choices,
                             widget=forms.RadioSelect, initial=BankAccount.Type.SAVINGS)
    joint = forms.BooleanField(label=_("Share it with another customer (joint account)"), required=False)
    co_holder_email = forms.EmailField(label=_("Co-holder's email"), required=False, help_text=_(
        "They must already bank with us and be verified. They'll be asked to agree, then we review it."))

    field_order = ["type", "joint", "co_holder_email", "mandate", "sole_limit"]

    def clean(self):
        data = super().clean()
        if not data.get("joint"):
            for field in ("mandate", "sole_limit"):
                self.errors.pop(field, None)
            data.update(co_holder_email="", mandate=Mandate.EITHER, sole_limit=None)
        elif not data.get("co_holder_email"):
            self.add_error("co_holder_email", _("Enter the email of the customer who will share the account."))
        return data


class CardRequestForm(forms.Form):
    """Which of the customer's open accounts a new virtual card should draw on."""

    account = forms.ModelChoiceField(label=_("Account"), queryset=BankAccount.objects.none(), empty_label=None)

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        has_card = Card.objects.filter(account=OuterRef("pk"), holder=user, status__in=Card.LIVE_STATUSES)
        self.fields["account"].queryset = accounts_of(user).open().exclude(Exists(has_card))
        self.fields["account"].label_from_instance = lambda account: f"{account.get_type_display()} · {account.number}"
