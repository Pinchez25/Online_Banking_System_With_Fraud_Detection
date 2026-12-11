from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.shortcuts import redirect
from django.utils.translation import gettext_lazy as _

from bank.services.bank_accounts import current_account


class OpenAccountRequiredMixin(LoginRequiredMixin):
    """Pages that only make sense with an open bank account that money may leave."""

    def dispatch(self, request, *args, **kwargs):
        account = current_account(request) if request.user.is_authenticated else None
        if request.user.is_authenticated and not (account and account.can_transact):
            messages.info(request, _("This is available once your account is open and in good standing."))
            return redirect("bank:dashboard")
        return super().dispatch(request, *args, **kwargs)
