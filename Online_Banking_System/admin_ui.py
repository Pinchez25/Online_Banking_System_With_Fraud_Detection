"""Unfold back-office: sidebar navigation, badges, environment tag and dashboard."""
from __future__ import annotations

import json
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.models import Group
from django.core.cache import cache
from django.db.models import Count, Q, Sum
from django.db.models.functions import TruncDate
from django.urls import reverse
from django.utils import timezone

from accounts.models import KYC, Profile, User
from bank.models import AccountRequest, BankAccount, Beneficiary, Card, Notification, Transaction, held_by_block
from events.models import OutboxEvent
from fraud.models import FraudModelVersion, RiskAssessment
from institution.services import format_money, institution_name
from loans.models import Loan

BADGE_CACHE_KEY = "admin:badge-counts"
BADGE_CACHE_SECONDS = 15
CHART_DAYS = 14
REVIEW_QUEUE_SIZE = 8

PENDING, SCREENING = Transaction.Status.PENDING, Transaction.Status.SCREENING
APPROVAL_QUEUE = {"status__exact": PENDING, "held": "no"}
OPEN_REVIEW = Q(transaction__status=PENDING, decision=RiskAssessment.Decision.REVIEW)


def _changelist(model, **filters) -> str:
    url = reverse(f"admin:{model._meta.app_label}_{model._meta.model_name}_changelist")
    return f"{url}?{'&'.join(f'{k}={v}' for k, v in filters.items())}" if filters else url


def _compute_badge_counts() -> dict[str, int]:
    transactions = Transaction.objects.aggregate(
        awaiting=Count("pk", filter=Q(status=PENDING)),
        in_review=Count("pk", filter=Q(status=PENDING, risk_assessment__decision=RiskAssessment.Decision.REVIEW)),
        held=Count("pk", filter=Q(held_by_block(), status=PENDING)),
    )
    customers = User.objects.aggregate(blocked=Count("pk", filter=Q(is_blocked=True)))
    transactions["awaiting"] -= transactions["held"]
    return {
        **transactions,
        **customers,
        "applications": KYC.objects.filter(status=KYC.Status.SUBMITTED).count(),
        "account_requests": AccountRequest.objects.filter(status=AccountRequest.Status.UNDER_REVIEW).count(),
        "loan_applications": Loan.objects.filter(status=Loan.Status.APPLIED).count(),
        "unpublished": OutboxEvent.objects.filter(published_at__isnull=True).count(),
    }


def badge_counts() -> dict[str, int]:
    return cache.get_or_set(BADGE_CACHE_KEY, _compute_badge_counts, BADGE_CACHE_SECONDS)


def _badge(key: str) -> str:
    return str(badge_counts()[key] or "")


def awaiting_badge(request):
    return _badge("awaiting")


def review_badge(request):
    return _badge("in_review")


def held_badge(request):
    return _badge("held")


def blocked_badge(request):
    return _badge("blocked")


def outbox_badge(request):
    return _badge("unpublished")


def applications_badge(request):
    return _badge("applications")


def account_requests_badge(request):
    return _badge("account_requests")


def loan_applications_badge(request):
    return _badge("loan_applications")


def environment(request):
    return ["Development", "warning"] if settings.DEBUG else ["Production", "danger"]


def navigation(request) -> list[dict]:
    user = request.user

    def item(title, icon, model, *, badge=None, badge_variant="primary", **filters):
        if not user.has_perm(f"{model._meta.app_label}.view_{model._meta.model_name}"):
            return None
        entry = {"title": title, "icon": icon, "link": _changelist(model, **filters)}
        if badge:
            entry |= {"badge": f"Online_Banking_System.admin_ui.{badge}", "badge_variant": badge_variant}
        return entry

    groups = [
        ("Overview", [{"title": "Dashboard", "icon": "dashboard", "link": reverse("admin:index")}]),
        ("Banking", [
            item("Approval queue", "pending_actions", Transaction, badge="awaiting_badge", **APPROVAL_QUEUE),
            item("On hold", "front_hand", Transaction, badge="held_badge", badge_variant="danger", held="yes"),
            item("All transactions", "receipt_long", Transaction),
            item("Bank accounts", "account_balance", BankAccount),
            item("Joint account requests", "group_add", AccountRequest, badge="account_requests_badge",
                 badge_variant="warning", status__exact=AccountRequest.Status.UNDER_REVIEW),
            item("Cards", "credit_card", Card),
            item("Beneficiaries", "contacts", Beneficiary),
            item("Notifications", "notifications", Notification),
        ]),
        ("Lending", [
            item("Loan applications", "request_quote", Loan, badge="loan_applications_badge", badge_variant="warning",
                 status__exact=Loan.Status.APPLIED),
            item("All loans", "account_balance_wallet", Loan),
        ]),
        ("Fraud", [
            item("Manual review", "policy", RiskAssessment, badge="review_badge", badge_variant="warning",
                 decision__exact="review", transaction__status__exact=PENDING),
            item("Risk assessments", "shield", RiskAssessment),
            item("Model versions", "model_training", FraudModelVersion),
        ]),
        ("Customers", [
            item("KYC review", "how_to_reg", KYC, badge="applications_badge", badge_variant="warning",
                 status__exact=KYC.Status.SUBMITTED),
            item("KYC records", "fact_check", KYC),
            item("Customers", "person", User),
            item("Blocked customers", "block", User, badge="blocked_badge", badge_variant="danger", is_blocked__exact=1),
            item("Profiles", "badge", Profile),
            item("Groups", "group", Group),
        ]),
        ("Platform", [
            item("Event outbox", "outbox", OutboxEvent, badge="outbox_badge", badge_variant="danger", published="no"),
        ]),
    ]
    return [
        {"title": title, "separator": True, "items": visible}
        for title, entries in groups
        if (visible := [entry for entry in entries if entry])
    ]



def _kpis(today_start) -> list[dict]:
    counts = badge_counts()
    today = Transaction.objects.filter(date__gte=today_start).aggregate(
        total=Count("pk"),
        volume=Sum("amount", filter=Q(status=Transaction.Status.APPROVED)),
        blocked=Count("pk", filter=Q(risk_assessment__decision=RiskAssessment.Decision.BLOCK)),
        screening=Count("pk", filter=Q(status=SCREENING)),
    )
    block_rate = today["blocked"] / today["total"] if today["total"] else 0
    return [
        {"title": "Awaiting approval", "value": counts["awaiting"], "href": _changelist(Transaction, **APPROVAL_QUEUE),
         "footer": f"{today['screening']} still in fraud screening"},
        {"title": "Manual review", "value": counts["in_review"],
         "href": _changelist(RiskAssessment, decision__exact="review", transaction__status__exact=PENDING),
         "footer": "Flagged by behavioural rules or the model"},
        {"title": "Blocked customers", "value": counts["blocked"], "href": _changelist(User, is_blocked__exact=1),
         "footer": f"{today['blocked']} transactions blocked today ({block_rate:.1%})"},
        {"title": "Approved volume today", "value": f"{format_money(today['volume'] or 0)}",
         "href": _changelist(Transaction, status__exact=Transaction.Status.APPROVED),
         "footer": f"{today['total']} transactions requested today"},
    ]


def _decision_chart(since) -> str:
    rows = (
        RiskAssessment.objects.filter(created_at__gte=since)
        .annotate(day=TruncDate("created_at"))
        .values("day")
        .annotate(**{d: Count("pk", filter=Q(decision=d)) for d in RiskAssessment.Decision.values})
        .order_by("day")
    )
    by_day = {row["day"]: row for row in rows}
    days = [since.date() + timedelta(days=offset) for offset in range(CHART_DAYS)]
    colours = {"allow": "var(--color-primary-600)", "review": "#f59e0b", "block": "#dc2626"}
    return json.dumps({
        "labels": [day.strftime("%d %b") for day in days],
        "datasets": [
            {"label": str(label), "data": [by_day.get(day, {}).get(value, 0) for day in days],
             "borderColor": colours[value], "backgroundColor": colours[value]}
            for value, label in RiskAssessment.Decision.choices
        ],
    })


def _review_queue() -> dict:
    assessments = (
        RiskAssessment.objects.filter(OPEN_REVIEW)
        .select_related("transaction__account")
        .only("risk_score", "reasons", "created_at", "transaction__transaction_id", "transaction__type",
              "transaction__amount", "transaction__account__number")
        .order_by("-risk_score")[:REVIEW_QUEUE_SIZE]
    )
    return {
        "headers": ["Reference", "Account", f"Amount ({settings.BANK_CURRENCY})", "Risk", "Why"],
        "rows": [
            [
                a.transaction.transaction_id,
                a.transaction.account.number,
                f"{a.transaction.amount:,.2f}",
                f"{a.risk_score:.2f}",
                ", ".join(hit["code"].replace("_", " ") for hit in a.reasons) or "model score",
            ]
            for a in assessments
        ],
    }


def dashboard(request, context: dict) -> dict:
    now = timezone.now()
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    model = FraudModelVersion.objects.filter(is_active=True).only(
        "version", "name", "metrics", "review_threshold", "block_threshold", "created_at"
    ).first()
    context.update({
        "kpis": _kpis(today_start),
        "decision_chart": _decision_chart(today_start - timedelta(days=CHART_DAYS - 1)),
        "review_queue": _review_queue(),
        "review_queue_url": _changelist(RiskAssessment, decision__exact="review", transaction__status__exact=PENDING),
        "active_model": model,
        "active_model_test": (model.metrics.get("test", {}) if model else {}),
        "models_url": _changelist(FraudModelVersion),
    })
    return context


def site_title(request):
    return institution_name()
