"""Who may decide what. Staff never approve their own money movements, loans or
account applications (four-eyes rule) unless ALLOW_SELF_APPROVAL is on, which
only ever applies with DEBUG on."""
from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.utils.translation import gettext as _


class SelfApprovalError(PermissionDenied):
    pass


def ensure_not_own(reviewer, *owner_ids, subject: str) -> None:
    self_approval_allowed = settings.ALLOW_SELF_APPROVAL and settings.DEBUG
    if reviewer is None or self_approval_allowed or reviewer.pk not in owner_ids:
        return
    raise SelfApprovalError(
        _("You can't approve your own %(subject)s; another staff member must. "
          "For single-user testing in development (DEBUG on), set ALLOW_SELF_APPROVAL=true.") % {
            "subject": subject,
        }
    )
