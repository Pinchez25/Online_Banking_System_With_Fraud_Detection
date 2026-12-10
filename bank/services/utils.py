import secrets

from django.utils.translation import gettext as _

from institution.services import format_money

# Crockford-style Base32 alphabet: excludes ambiguous characters such as 0/O and 1/I.
TRANSACTION_REFERENCE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
TRANSACTION_REFERENCE_LENGTH = 10


def generate_transaction_id():
    """Generate a short, opaque, cryptographically random transaction reference.

    Ten Base32 characters provide 50 bits of randomness while remaining short enough
    for a customer-facing transaction code. The database UNIQUE constraint is the
    final authority on uniqueness; generation is intentionally independent of
    transaction volume and does not expose an account's transaction count.
    """
    return "".join(
        secrets.choice(TRANSACTION_REFERENCE_ALPHABET)
        for _ in range(TRANSACTION_REFERENCE_LENGTH)
    )


def insufficient_funds_message(account) -> str:
    if account.held_balance:
        return _("Insufficient funds. You can spend %(available)s; %(held)s is on hold for a reversal request.") % {
            "available": format_money(account.available_balance), "held": format_money(account.held_balance)}
    return _("Insufficient funds. Your balance is %(balance)s.") % {"balance": format_money(account.bank_balances)}
