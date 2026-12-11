from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.translation import gettext as _

from accounts.models import User
from bank.models import AccountHolder, BankAccount, Card, CardDetailsAccess, Notification
from bank.services.notifications import create_alert
from bank.services.onboarding import issue_card

_TRANSITIONS = {
    "freeze": ((Card.Status.ACTIVE,), Card.Status.FROZEN),
    "unfreeze": ((Card.Status.FROZEN,), Card.Status.ACTIVE),
    "cancel": (Card.LIVE_STATUSES, Card.Status.CANCELLED),
}


class CardRequestError(Exception):
    pass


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


def cards_of(owner):
    """The customer's own cards, active ones first, newest first."""
    return (Card.objects.filter(holder_id=owner.pk).select_related("account", "holder")
            .order_by("status", "-issued_at"))


def set_card_state(*, owner, card_id, action: str) -> Card:
    """Freeze, unfreeze or cancel one of `owner`'s cards. Cancelled cards cannot change."""
    from_statuses, to_status = _TRANSITIONS[action]
    card = get_object_or_404(Card, pk=card_id, holder_id=owner.pk)
    if card.status in from_statuses:
        card.status = to_status
        card.save(update_fields=["status"])
    return card


def request_card(*, owner: User, account_id) -> Card:
    """Issue `owner` a virtual debit card on one of their open accounts, at once. A holder has at
    most one live card per account; cancelling it frees the slot for a replacement."""
    with transaction.atomic():
        owner = User.objects.select_for_update().get(pk=owner.pk)
        if owner.is_blocked:
            raise CardRequestError(_("New cards can't be issued while your accounts are restricted."))
        holding = (AccountHolder.objects.select_related("account")
                   .filter(customer=owner, account_id=account_id).first())
        if holding is None:
            raise CardRequestError(_("Choose one of your accounts."))
        account = holding.account
        if account.status != BankAccount.Status.ACTIVE:
            raise CardRequestError(_("Cards can only be issued on an open account."))
        if Card.objects.filter(account=account, holder=owner, status__in=Card.LIVE_STATUSES).exists():
            raise CardRequestError(_("You already have a card on this account. Cancel it to get a new one."))
        card = issue_card(account, owner)
        create_alert(recipient_id=owner.pk, level=Notification.Level.SUCCESS, title="Virtual card ready",
                     body=f"Your virtual debit card ending {card.last4} on account {account.number} is active.")
    return card


def reveal_card_details(*, owner, card_id, password: str, ip_address: str | None = None) -> CardDetails:
    """Show one of `owner`'s active cards in full once they re-enter their password. Every
    attempt is logged and counts towards an hourly limit; a success alerts the customer."""
    card = get_object_or_404(Card, pk=card_id, holder_id=owner.pk)
    with transaction.atomic():
        User.objects.select_for_update().filter(pk=owner.pk).first()  # serialises attempts against the limit
        since = timezone.now() - timedelta(hours=1)
        if (CardDetailsAccess.objects.filter(customer_id=owner.pk, created_at__gte=since).count()
                >= settings.CARD_DETAILS["MAX_ATTEMPTS_PER_HOUR"]):
            raise CardDetailsError(_("Too many attempts to view card details. Try again later."), status=429)
        if owner.is_blocked:
            raise CardDetailsError(_("Card details are unavailable while your account is restricted."), status=403)
        if card.status != Card.Status.ACTIVE:
            raise CardDetailsError(_("Only an active card's details can be shown."), status=403)
        succeeded = owner.check_password(password or "")
        CardDetailsAccess.objects.create(card=card, customer_id=owner.pk, succeeded=succeeded, ip_address=ip_address)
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
