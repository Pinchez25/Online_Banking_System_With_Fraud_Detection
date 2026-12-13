"""The kinds of bank account a customer can hold, and who must sign for money leaving a joint one."""
from decimal import Decimal

from django.db import models
from django.utils.translation import gettext_lazy as _


class AccountType(models.TextChoices):
    SAVINGS = "savings", _("Savings")
    CURRENT = "current", _("Current")


class Mandate(models.TextChoices):
    """Who signs for withdrawals and transfers from a joint account. Deposits never need a signature."""

    EITHER = "either", _("Either holder alone")
    LIMIT = "limit", _("Either holder up to a limit, both above it")
    BOTH = "both", _("Both holders together")


def sole_signing_limit(mandate: str, limit: Decimal | None) -> Decimal | None:
    """How much one holder may move alone under `mandate`; None means any amount."""
    if mandate == Mandate.BOTH:
        return Decimal("0")
    if mandate == Mandate.LIMIT:
        return limit
    return None


def is_stricter(mandate: str, limit, than_mandate: str, than_limit) -> bool:
    """True when `mandate` lets one holder move less alone than `than_mandate` does."""
    new, current = sole_signing_limit(mandate, limit), sole_signing_limit(than_mandate, than_limit)
    return new is not None and (current is None or new < current)
