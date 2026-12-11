"""The kinds of bank account a customer can hold."""
from django.db import models
from django.utils.translation import gettext_lazy as _


class AccountType(models.TextChoices):
    SAVINGS = "savings", _("Savings")
    CURRENT = "current", _("Current")
