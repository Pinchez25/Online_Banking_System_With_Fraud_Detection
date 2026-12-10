from __future__ import annotations

from django.utils.translation import gettext as _

from bank.models import Transaction


class RequestKeyReused(Exception):
    def __init__(self):
        super().__init__(_("This form was already used for a different request. Reload the page and try again."))


def earlier_request(account_id, request_key, *, txn_type, amount, recipient_id=None) -> Transaction | None:
    """The transaction this request already created, if any. Call it with the account row locked."""
    if request_key is None:
        return None
    earlier = Transaction.objects.filter(account_id=account_id, request_key=request_key).first()
    if earlier and (earlier.type, earlier.amount, earlier.recipient_id) != (txn_type, amount, recipient_id):
        raise RequestKeyReused()
    return earlier
