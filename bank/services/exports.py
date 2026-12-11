"""The downloadable documents: transaction history as CSV or PDF, and monthly statements."""
from __future__ import annotations

from collections.abc import Iterator, Sequence

from django.conf import settings
from django.db.models import QuerySet

from bank import ledger
from bank.models import Transaction
from bank.services import documents, history
from bank.services.statements import Statement
from institution.services import format_money

STATEMENT_HEADERS = ("Date", "Reference", "Description", "Money out", "Money in", "Balance")


def _holder_name(user) -> str:
    return user.get_full_name() or user.username


def history_csv(queryset: QuerySet[Transaction], account_id) -> Iterator[str]:
    return documents.csv_lines(history.EXPORT_HEADERS,
                               (row.export_cells() for row in history.rows(queryset, account_id)))


def history_pdf(queryset: QuerySet[Transaction], *, user, account, filters: Sequence[tuple[str, str]]) -> bytes:
    """At most EXPORT_PDF_MAX_ROWS rows, with a note when there are more. `filters` are (label, value) pairs."""
    limit = settings.EXPORT_PDF_MAX_ROWS
    rows = [row.export_cells() for row in history.rows(queryset[: limit + 1], account.pk if account else None)]
    note = (f"Showing the {limit:,} most recent matching transactions. Narrow the date range to export the rest."
            if len(rows) > limit else "")
    return documents.render_pdf(
        title="Transaction history",
        details=[("Account holder", _holder_name(user)),
                 ("Account number", account.number if account else "Not yet assigned"),
                 ("Filters", ", ".join(f"{label}: {value}" for label, value in filters) or "None")],
        headers=history.EXPORT_HEADERS, rows=rows[:limit], numeric_columns=(5,),
        col_widths=(32, 28, 90, 35, 35, 37), note=note,
    )


def statement_pdf(statement: Statement, *, user, account) -> bytes:
    rows = [
        (line.row.date.strftime("%d %b %Y"), line.row.reference, line.row.description,
         f"{line.row.amount:,.2f}" if line.row.direction == ledger.DEBIT else "",
         f"{line.row.amount:,.2f}" if line.row.direction == ledger.CREDIT else "",
         f"{line.balance:,.2f}")
        for line in statement.lines
    ]
    return documents.render_pdf(
        title=f"Statement · {statement.label}",
        details=[("Account holder", _holder_name(user)),
                 ("Account number", account.number),
                 ("Opening balance", f"{format_money(statement.opening_balance)}"),
                 ("Money in", f"{format_money(statement.money_in)}"),
                 ("Money out", f"{format_money(statement.money_out)}"),
                 ("Closing balance", f"{format_money(statement.closing_balance)}")],
        headers=STATEMENT_HEADERS, rows=rows, numeric_columns=(3, 4, 5),
        col_widths=(30, 30, 97, 35, 35, 40),
        note="" if rows else "No completed transactions in this period.",
    )
