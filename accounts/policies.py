"""Who may decide what. Staff never approve their own money movements, loans or
account applications (four-eyes rule) unless ALLOW_SELF_APPROVAL is on, which
only ever applies with DEBUG on."""
from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.utils.translation import gettext as _

from bank.models import AccountHolder


class SelfApprovalError(PermissionDenied):
    pass


def ensure_not_own(reviewer, *, accounts=(), customers=(), subject: str) -> None:
    """Refuse when `reviewer` is one of `customers` or holds one of the bank `accounts` (ids)."""
    if reviewer is None or (settings.ALLOW_SELF_APPROVAL and settings.DEBUG):
        return
    owns = reviewer.pk in customers or AccountHolder.objects.holds(reviewer, *accounts)
    if not owns:
        return
    raise SelfApprovalError(
        _("You can't approve your own %(subject)s; another staff member must. "
          "For single-user testing in development (DEBUG on), set ALLOW_SELF_APPROVAL=true.") % {
            "subject": subject,
        }
    )
