"""A bank account's transaction history: one query and one row shape, shared by the
dashboard, the transactions page and the CSV/PDF exports."""
from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal

from django.conf import settings
from django.db.models import Prefetch, Q, QuerySet

from accounts.models import User
from bank import ledger
from bank.ledger import TransactionType
from bank.models import Transaction

_HOLDERS = User.objects.only("username", "first_name", "last_name")
EXPORT_HEADERS = ("Date", "Reference", "Description", "Type", "Status", f"Amount ({settings.BANK_CURRENCY})")


@dataclass(frozen=True, slots=True)
class TransactionRow:
    date: datetime
    reference: str
    type: str
    description: str
    amount: Decimal
    direction: str
    status: str
    status_display: str

    @property
    def signed_amount(self) -> Decimal:
        return self.amount if self.direction == ledger.CREDIT else -self.amount

    def export_cells(self) -> tuple[str, ...]:
        return (self.date.strftime("%Y-%m-%d %H:%M"), self.reference, self.description, self.type,
                self.status_display, f"{self.signed_amount:,.2f}")


def _name(account) -> str:
    return account.holder_names


def transactions_for(account_id) -> QuerySet[Transaction]:
    """Sent and received transactions, newest first. Served by the (account, -date)
    and (recipient, -date) indexes."""
    return (
        Transaction.objects.filter(ledger.involving(account_id))
        .select_related("account", "recipient", "reverses")
        .only("date", "transaction_id", "type", "amount", "status", "account_id", "recipient_id",
              "reverses__transaction_id", "account__number", "recipient__number")
        .prefetch_related(Prefetch("account__holders", queryset=_HOLDERS),
                          Prefetch("recipient__holders", queryset=_HOLDERS))
        .order_by("-date")
    )


def filtered_for(account, filters: dict) -> QuerySet[Transaction]:
    """`account`'s history narrowed by `filters`; nothing when there is no account."""
    queryset = transactions_for(account.pk) if account else Transaction.objects.none()
    return apply_filters(queryset, **filters)


def apply_filters(queryset: QuerySet[Transaction], *, type="", status="", date_from: date | None = None,
                  date_to: date | None = None, q="") -> QuerySet[Transaction]:
    if type:
        queryset = queryset.filter(type=type)
    if status:
        queryset = queryset.filter(status=status)
    if date_from:
        queryset = queryset.filter(date__gte=datetime.combine(date_from, time.min))
    if date_to:
        queryset = queryset.filter(date__lte=datetime.combine(date_to, time.max))
    if q:
        queryset = queryset.filter(Q(transaction_id__iexact=q.strip()) | Q(transaction_id__istartswith=q.strip()))
    return queryset


def to_row(txn: Transaction, account_id) -> TransactionRow:
    incoming = txn.recipient_id == account_id
    if txn.reverses_id:
        description = f"Reversal of {txn.reverses.transaction_id}"
    elif txn.type == TransactionType.TRANSFER:
        description = f"Transfer from {_name(txn.account)}" if incoming else f"Transfer to {_name(txn.recipient)}"
    else:
        description = txn.get_type_display()
    return TransactionRow(
        date=txn.date,
        reference=txn.transaction_id,
        type=txn.get_type_display(),
        description=description,
        amount=txn.amount,
        direction=ledger.direction(txn.type, is_recipient=incoming),
        status=txn.status,
        status_display=txn.get_status_display(),
    )


def rows(queryset: QuerySet[Transaction], account_id, *, chunk_size: int = 2000) -> Iterator[TransactionRow]:
    """Stream rows with a server-side cursor; exports never load the whole history."""
    for txn in queryset.iterator(chunk_size=chunk_size):
        yield to_row(txn, account_id)
