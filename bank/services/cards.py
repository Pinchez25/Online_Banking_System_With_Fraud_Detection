from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.translation import gettext as _

from accounts.models import Account
from bank.models import Card, CardDetailsAccess, Notification
from bank.services.notifications import create_alert

_TRANSITIONS = {
    "freeze": (Card.Status.ACTIVE, Card.Status.FROZEN),
    "unfreeze": (Card.Status.FROZEN, Card.Status.ACTIVE),
}


class CardDetailsError(Exception):
    """A refused request to see card details; `status` is the HTTP status to answer with."""

    def __init__(self, message: str, *, status: int = 400):
        super().__init__(message)
        self.message, self.status = message, status


@dataclass(frozen=True, slots=True)
class CardDetails:
    number: str
    expiry: str
    holder: str


def set_card_state(*, owner, card_id, action: str) -> Card:
    """Freeze or unfreeze one of `owner`'s cards. Cancelled cards cannot change."""
    from_status, to_status = _TRANSITIONS[action]
    card = get_object_or_404(Card, pk=card_id, account_id=owner.pk)
    if card.status == from_status:
        card.status = to_status
        card.save(update_fields=["status"])
    return card


def has_usable_card(account_id) -> bool:
    return Card.objects.filter(account_id=account_id, status=Card.Status.ACTIVE).exists()


def reveal_card_details(*, owner, card_id, password: str, ip_address: str | None = None) -> CardDetails:
    """Show one of `owner`'s active cards in full once they re-enter their password. Every
    attempt is logged and counts towards an hourly limit; a success alerts the customer."""
    card = get_object_or_404(Card, pk=card_id, account_id=owner.pk)
    with transaction.atomic():
        Account.objects.select_for_update().filter(pk=owner.pk).first()  # serialises attempts against the limit
        since = timezone.now() - timedelta(hours=1)
        if (CardDetailsAccess.objects.filter(account_id=owner.pk, created_at__gte=since).count()
                >= settings.CARD_DETAILS["MAX_ATTEMPTS_PER_HOUR"]):
            raise CardDetailsError(_("Too many attempts to view card details. Try again later."), status=429)
        if owner.is_blocked:
            raise CardDetailsError(_("Card details are unavailable while your account is restricted."), status=403)
        if card.status != Card.Status.ACTIVE:
            raise CardDetailsError(_("Only an active card's details can be shown."), status=403)
        succeeded = owner.check_password(password or "")
        CardDetailsAccess.objects.create(card=card, account_id=owner.pk, succeeded=succeeded, ip_address=ip_address)
        if succeeded:
            create_alert(
                recipient_id=owner.pk, level=Notification.Level.WARNING, title="Card details viewed",
                body=f"The full details of your card ending {card.last4} were shown. If this wasn't you, "
                     "freeze the card and change your password.",
            )
    if not succeeded:
        raise CardDetailsError(_("That password is incorrect."))
    number = card.decrypt_number()
    return CardDetails(number=" ".join(number[i:i + 4] for i in range(0, len(number), 4)), expiry=card.expiry,
                       holder=owner.get_full_name() or owner.username)
