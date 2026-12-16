import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from accounts.validators import validate_card_number
from bank.ledger import OUTGOING_TYPES, TransactionType
from bank.products import AccountType, Mandate, sole_signing_limit
from bank.services import card_vault
from bank.services.utils import TRANSACTION_REFERENCE_LENGTH, generate_transaction_id
from institution.services import format_money, institution_name


class StatusTransitionError(ValueError):
    pass


class BankAccountQuerySet(models.QuerySet):
    def held_by(self, user):
        return self.filter(holdings__customer=user)

    def open(self):
        return self.filter(status=BankAccount.Status.ACTIVE)


class BankAccount(models.Model):
    """A product the bank opens for one or more customers. Balances, payments, cards and loans belong here."""

    Type = AccountType

    class Status(models.TextChoices):
        ACTIVE = "active", _("Active")
        FROZEN = "frozen", _("Frozen by the bank")
        CLOSED = "closed", _("Closed")

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    number = models.CharField(_("Account number"), max_length=12, unique=True, editable=False)
    type = models.CharField(_("Type"), max_length=10, choices=Type.choices, default=Type.SAVINGS)
    balance = models.DecimalField(_("Balance"), max_digits=12, decimal_places=2, default=0)
    held_balance = models.DecimalField(_("On hold"), max_digits=12, decimal_places=2, default=0, editable=False)
    status = models.CharField(_("Status"), max_length=10, choices=Status.choices, default=Status.ACTIVE)
    opened_at = models.DateTimeField(_("Opened"), default=timezone.now, editable=False)
    holders = models.ManyToManyField(settings.AUTH_USER_MODEL, through="AccountHolder", related_name="bank_accounts",
                                     verbose_name=_("Holders"))
    mandate = models.CharField(_("Signing mandate"), max_length=10, choices=Mandate.choices, default=Mandate.EITHER)
    sole_limit = models.DecimalField(_("Sole signing limit"), max_digits=12, decimal_places=2, null=True, blank=True,
                                     help_text=_("The most one holder may move alone, under the limit mandate."))
    proposed_mandate = models.CharField(_("Proposed mandate"), max_length=10, choices=Mandate.choices, blank=True,
                                        editable=False)
    proposed_sole_limit = models.DecimalField(_("Proposed sole signing limit"), max_digits=12, decimal_places=2,
                                              null=True, blank=True, editable=False)
    mandate_proposed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
                                            related_name="+", editable=False, verbose_name=_("Mandate proposed by"))
    closure_requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True,
                                             blank=True, related_name="+", editable=False,
                                             verbose_name=_("Closure asked for by"))
    closure_requested_at = models.DateTimeField(_("Closure asked for at"), null=True, blank=True, editable=False)

    objects = BankAccountQuerySet.as_manager()

    class Meta:
        verbose_name = _("bank account")
        verbose_name_plural = _("bank accounts")
        ordering = ["opened_at"]
        constraints = [
            models.CheckConstraint(condition=Q(balance__gte=0), name="bankaccount_balance_non_negative"),
            models.CheckConstraint(condition=Q(held_balance__gte=0, balance__gte=models.F("held_balance")),
                                   name="bankaccount_held_within_balance"),
            models.CheckConstraint(condition=Q(mandate="limit", sole_limit__gt=0)
                                   | (~Q(mandate="limit") & Q(sole_limit__isnull=True)),
                                   name="bankaccount_limit_iff_limit_mandate"),
            models.CheckConstraint(condition=Q(proposed_mandate="", proposed_sole_limit__isnull=True,
                                                 mandate_proposed_by__isnull=True)
                                   | Q(proposed_mandate="limit", proposed_sole_limit__gt=0,
                                       mandate_proposed_by__isnull=False)
                                   | (Q(proposed_mandate__in=["either", "both"], proposed_sole_limit__isnull=True,
                                        mandate_proposed_by__isnull=False)),
                                   name="bankaccount_whole_mandate_proposal"),
            models.CheckConstraint(condition=Q(closure_requested_by__isnull=True, closure_requested_at__isnull=True)
                                   | Q(closure_requested_by__isnull=False, closure_requested_at__isnull=False),
                                   name="bankaccount_whole_closure_request"),
        ]

    def __str__(self):
        return f"{self.get_type_display()} · {self.number}"

    @property
    def available_balance(self):
        return self.balance - self.held_balance

    def has_blocked_holder(self) -> bool:
        return self.holdings.filter(customer__is_blocked=True).exists()

    @property
    def can_transact(self) -> bool:
        """Money may leave this account: it is active and no holder is blocked."""
        return self.status == self.Status.ACTIVE and not self.has_blocked_holder()

    @property
    def holder_names(self) -> str:
        """The holders' names; prefetch `holders` when listing many accounts."""
        return " & ".join(h.get_full_name() or h.username for h in self.holders.all()) or self.number

    def primary_holder(self):
        return self.holders.filter(holdings__role=AccountHolder.Role.PRIMARY).first()

    def is_held_by(self, customer) -> bool:
        return AccountHolder.objects.holds(customer, self.pk)

    @property
    def is_joint(self) -> bool:
        """More than one holder; prefetch `holders` when listing many accounts."""
        return len(self.holders.all()) > 1

    def needs_both_holders(self, amount) -> bool:
        """Money leaving this account needs a second holder to sign, under its mandate."""
        alone = sole_signing_limit(self.mandate, self.sole_limit)
        return alone is not None and amount > alone and self.is_joint

    @staticmethod
    def describe_mandate(mandate: str, limit) -> str:
        if mandate == Mandate.LIMIT:
            return _("Either of you up to %(limit)s, both of you above it") % {"limit": format_money(limit)}
        return {Mandate.EITHER: _("Either of you alone"), Mandate.BOTH: _("Both of you together")}[mandate]

    @property
    def mandate_display(self) -> str:
        return self.describe_mandate(self.mandate, self.sole_limit)

    @property
    def proposed_mandate_display(self) -> str:
        return self.describe_mandate(self.proposed_mandate, self.proposed_sole_limit) if self.proposed_mandate else ""


class AccountHolderQuerySet(models.QuerySet):
    def of(self, *account_ids):
        return self.filter(account_id__in=[account_id for account_id in account_ids if account_id])

    def holds(self, customer, *account_ids) -> bool:
        """`customer` holds at least one of the accounts."""
        return self.of(*account_ids).filter(customer_id=customer.pk).exists()

    def customer_ids(self, account_id, *, except_for=None) -> list:
        """The account's holders, leaving out `except_for` (the customer who asked, say)."""
        holdings = self.of(account_id)
        if except_for is not None:
            holdings = holdings.exclude(customer_id=except_for.pk)
        return list(holdings.values_list("customer_id", flat=True))


class AccountHolder(models.Model):
    class Role(models.TextChoices):
        PRIMARY = "primary", _("Primary holder")
        JOINT = "joint", _("Joint holder")

    account = models.ForeignKey(BankAccount, on_delete=models.PROTECT, related_name="holdings",
                                verbose_name=_("Account"))
    customer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="holdings",
                                 verbose_name=_("Customer"))
    role = models.CharField(_("Role"), max_length=10, choices=Role.choices, default=Role.PRIMARY)
    added_at = models.DateTimeField(_("Added"), auto_now_add=True)

    objects = AccountHolderQuerySet.as_manager()

    class Meta:
        verbose_name = _("account holder")
        verbose_name_plural = _("account holders")
        ordering = ["added_at"]
        constraints = [
            models.UniqueConstraint(fields=["account", "customer"], name="holder_once_per_account"),
            models.UniqueConstraint(fields=["account"], condition=Q(role="primary"), name="holder_one_primary"),
        ]

    def __str__(self):
        return f"{self.customer} · {self.account}"


class AccountRequest(models.Model):
    """A verified customer asking for another account. A personal account opens at once; a joint
    account waits for the co-holder to agree, then for the bank."""

    class Status(models.TextChoices):
        AWAITING_CO_HOLDER = "awaiting", _("Waiting for the co-holder")
        UNDER_REVIEW = "review", _("Under bank review")
        OPENED = "opened", _("Opened")
        DECLINED = "declined", _("Declined by the co-holder")
        REJECTED = "rejected", _("Not approved by the bank")
        CANCELLED = "cancelled", _("Cancelled")

    OPEN_STATUSES = (Status.AWAITING_CO_HOLDER, Status.UNDER_REVIEW)

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
                                     related_name="account_requests", verbose_name=_("Requested by"))
    type = models.CharField(_("Type"), max_length=10, choices=AccountType.choices)
    mandate = models.CharField(_("Signing mandate"), max_length=10, choices=Mandate.choices, default=Mandate.EITHER)
    sole_limit = models.DecimalField(_("Sole signing limit"), max_digits=12, decimal_places=2, null=True, blank=True)
    co_holder = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
                                  related_name="joint_invitations", verbose_name=_("Co-holder"))
    status = models.CharField(_("Status"), max_length=10, choices=Status.choices)
    requested_at = models.DateTimeField(_("Requested"), auto_now_add=True)
    responded_at = models.DateTimeField(_("Co-holder answered"), null=True, blank=True)
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
                                   related_name="+", verbose_name=_("Decided by"))
    decided_at = models.DateTimeField(_("Decided"), null=True, blank=True)
    decision_note = models.CharField(_("Decision"), max_length=500, blank=True)
    account = models.OneToOneField(BankAccount, on_delete=models.PROTECT, null=True, blank=True,
                                   related_name="request", verbose_name=_("Account opened"))

    class Meta:
        verbose_name = _("account request")
        verbose_name_plural = _("account requests")
        ordering = ["-requested_at"]
        indexes = [models.Index(fields=["status", "requested_at"], name="acctreq_status_idx")]
        constraints = [
            models.CheckConstraint(condition=Q(status="opened", account__isnull=False)
                                   | (~Q(status="opened") & Q(account__isnull=True)),
                                   name="acctreq_account_iff_opened"),
            models.CheckConstraint(condition=Q(co_holder__isnull=True) | ~Q(co_holder=models.F("requested_by")),
                                   name="acctreq_co_holder_not_self"),
            models.CheckConstraint(condition=Q(co_holder__isnull=False) | Q(status__in=["opened", "cancelled"]),
                                   name="acctreq_personal_opens_at_once"),
            models.UniqueConstraint(fields=["requested_by", "co_holder"], condition=Q(status__in=["awaiting", "review"]),
                                    name="acctreq_one_open_per_pair"),
            models.CheckConstraint(condition=Q(mandate="limit", sole_limit__gt=0)
                                   | (~Q(mandate="limit") & Q(sole_limit__isnull=True)),
                                   name="acctreq_limit_iff_limit_mandate"),
        ]

    def __str__(self):
        return f"{self.get_type_display()} · {self.requested_by}" + (f" & {self.co_holder}" if self.co_holder_id else "")

    @property
    def is_joint(self) -> bool:
        return self.co_holder_id is not None

    @property
    def is_open(self) -> bool:
        return self.status in self.OPEN_STATUSES

    @property
    def mandate_display(self) -> str:
        return BankAccount.describe_mandate(self.mandate, self.sole_limit)


def _blocked_holder(account_field: str) -> Exists:
    return Exists(AccountHolder.objects.filter(account=OuterRef(account_field), customer__is_blocked=True))


def held_by_block() -> Q:
    """Payments that wait while a holder is blocked: money leaving their account, or arriving in it."""
    return (Q(type__in=OUTGOING_TYPES) & _blocked_holder("account")) | Q(_blocked_holder("recipient"))


class TransactionQuerySet(models.QuerySet):
    def in_flight(self):
        """Asked for but not yet settled either way."""
        return self.filter(status__in=Transaction.OPEN_STATUSES)

    def on_hold(self):
        return self.filter(held_by_block(), status=Transaction.Status.PENDING)


class Transaction(models.Model):
    Type = TransactionType

    class Status(models.TextChoices):
        AWAITING_CO_HOLDER = "cosign", _("Waiting for the co-holder")
        SCREENING = "screening", _("Fraud screening")
        PENDING = "pending", _("Pending approval")
        APPROVED = "approved", _("Approved")
        REJECTED = "rejected", _("Rejected")
        FAILED = "failed", _("Failed")
        CANCELLED = "cancelled", _("Cancelled")

    TRANSITIONS = {
        Status.AWAITING_CO_HOLDER: frozenset({Status.SCREENING, Status.REJECTED, Status.CANCELLED}),
        Status.SCREENING: frozenset({Status.PENDING, Status.REJECTED, Status.FAILED}),
        Status.PENDING: frozenset({Status.APPROVED, Status.REJECTED, Status.FAILED}),
        Status.APPROVED: frozenset(),
        Status.REJECTED: frozenset(),
        Status.FAILED: frozenset(),
        Status.CANCELLED: frozenset(),
    }
    OPEN_STATUSES = (Status.AWAITING_CO_HOLDER, Status.SCREENING, Status.PENDING)

    id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
    )
    transaction_id = models.CharField(
        _("Transaction ID"),
        max_length=TRANSACTION_REFERENCE_LENGTH,
        default=generate_transaction_id,
        unique=True,
        editable=False,
        db_index=True,
    )
    account = models.ForeignKey(
        BankAccount,
        on_delete=models.PROTECT,
        related_name="transactions",
        verbose_name=_("Account"),
    )
    recipient = models.ForeignKey(
        BankAccount,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="received_transactions",
        verbose_name=_("Recipient"),
    )
    type = models.CharField(
        _("Type of Transaction"),
        max_length=1,
        choices=TransactionType.choices,
    )
    amount = models.DecimalField(
        _("Amount"),
        max_digits=12,
        decimal_places=2,
    )
    status = models.CharField(
        _("Status"),
        max_length=12,
        choices=Status.choices,
        default=Status.SCREENING,
    )
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        editable=False,
        related_name="requested_transactions",
        verbose_name=_("Requested by"),
    )
    co_signed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        editable=False,
        related_name="+",
        verbose_name=_("Co-signed by"),
    )
    co_signed_at = models.DateTimeField(
        _("Co-signed at"),
        null=True,
        blank=True,
        editable=False,
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="approved_transactions",
        verbose_name=_("Approved by"),
    )
    approved_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name=_("Approved at"),
    )
    reverses = models.OneToOneField(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        editable=False,
        related_name="reversal",
        verbose_name=_("Reverses"),
    )
    reversal_reason = models.CharField(
        _("Reversal reason"),
        max_length=255,
        blank=True,
        editable=False,
    )
    request_key = models.UUIDField(
        _("Request key"),
        null=True,
        blank=True,
        editable=False,
    )
    date = models.DateTimeField(
        auto_now_add=True,
        verbose_name=_("Date"),
    )

    class Meta:
        verbose_name = _("transaction")
        verbose_name_plural = _("transactions")
        ordering = ["-date"]
        indexes = [
            models.Index(
                fields=["account", "-date"],
                name="txn_account_date_idx",
            ),
            models.Index(
                fields=["recipient", "-date"],
                name="txn_recipient_date_idx",
            ),
            models.Index(
                fields=["-date"],
                condition=Q(status__in=["screening", "pending"]),
                name="txn_open_date_idx",
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(amount__gt=0),
                name="txn_amount_positive",
            ),
            models.CheckConstraint(
                condition=Q(type=TransactionType.TRANSFER, recipient__isnull=False)
                | (~Q(type=TransactionType.TRANSFER) & Q(recipient__isnull=True)),
                name="txn_recipient_iff_transfer",
            ),
            models.CheckConstraint(
                condition=Q(reverses__isnull=True) | ~Q(reversal_reason=""),
                name="txn_reversal_has_reason",
            ),
            models.UniqueConstraint(
                fields=["account", "request_key"],
                name="txn_request_key_per_account",
            ),
            models.CheckConstraint(
                condition=~Q(status="cosign") | Q(requested_by__isnull=False),
                name="txn_co_signing_has_requester",
            ),
            models.CheckConstraint(
                condition=Q(co_signed_by__isnull=True) | ~Q(co_signed_by=models.F("requested_by")),
                name="txn_co_signer_is_another_holder",
            ),
        ]
        permissions = [
            ("approve_transaction", "Can approve bank transactions"),
        ]

    objects = TransactionQuerySet.as_manager()

    def __str__(self):
        return self.transaction_id

    @property
    def held_by_block(self) -> bool:
        """held_by_block() for this row."""
        return (self.type in OUTGOING_TYPES and self.account.has_blocked_holder()) or bool(
            self.recipient_id and self.recipient.has_blocked_holder())

    @classmethod
    def from_db(cls, db, field_names, values, **kwargs):
        instance = super().from_db(db, field_names, values, **kwargs)
        instance._persisted_status = instance.__dict__.get("status")
        return instance

    def allowed_next_statuses(self) -> frozenset:
        return self.TRANSITIONS[getattr(self, "_persisted_status", None) or self.status]

    def _transition_error(self) -> str | None:
        persisted = getattr(self, "_persisted_status", None)
        if self._state.adding or persisted is None or self.status == persisted:
            return None
        if self.status not in self.TRANSITIONS[persisted]:
            return _("A transaction cannot go from %(from_status)s to %(to_status)s.") % {
                "from_status": self.Status(persisted).label.lower(),
                "to_status": self.Status(self.status).label.lower(),
            }
        return None

    def clean(self):
        errors = {}
        if transition_error := self._transition_error():
            errors["status"] = transition_error
        if self.type == TransactionType.TRANSFER and self.recipient_id is None:
            errors["recipient"] = _("A transfer needs a recipient.")
        if self.type != TransactionType.TRANSFER and self.recipient_id is not None:
            errors["recipient"] = _("A %(transaction_type)s has no recipient; only transfers do.") % {
                "transaction_type": self.get_type_display().lower(),
            }
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        if transition_error := self._transition_error():
            raise StatusTransitionError(transition_error)
        super().save(*args, **kwargs)
        self._persisted_status = self.status


class ReversalRequestQuerySet(models.QuerySet):
    def open(self):
        return self.filter(status__in=ReversalRequest.OPEN_STATUSES)

    def needs_decision(self):
        return self.filter(status=ReversalRequest.Status.UNDER_REVIEW)

    def overdue(self):
        """Open cases past their deadline: the recipient's answer, or the bank's decision."""
        now = timezone.now()
        return self.filter(Q(status=ReversalRequest.Status.AWAITING_RECIPIENT, respond_by__lt=now)
                           | Q(status=ReversalRequest.Status.UNDER_REVIEW, review_by__lt=now))


class ReversalRequest(models.Model):
    class Status(models.TextChoices):
        AWAITING_RECIPIENT = "awaiting", _("Awaiting recipient")
        UNDER_REVIEW = "review", _("Under bank review")
        REVERSED = "reversed", _("Reversed")
        DECLINED = "declined", _("Declined")
        CANCELLED = "cancelled", _("Cancelled")

    class Reason(models.TextChoices):
        WRONG_RECIPIENT = "wrong_recipient", _("Sent to the wrong account")
        WRONG_AMOUNT = "wrong_amount", _("Wrong amount sent")
        DUPLICATE = "duplicate", _("Paid twice")
        FRAUD = "fraud", _("Fraud or scam")
        BANK_ERROR = "bank_error", _("Bank error")
        OTHER = "other", _("Other")

    class Response(models.TextChoices):
        CONSENTED = "consented", _("Agreed to return it")
        DISPUTED = "disputed", _("Disputed")
        NO_RESPONSE = "no_response", _("Did not respond in time")

    OPEN_STATUSES = (Status.AWAITING_RECIPIENT, Status.UNDER_REVIEW)

    objects = ReversalRequestQuerySet.as_manager()

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    reference = models.CharField(_("Reference"), max_length=TRANSACTION_REFERENCE_LENGTH,
                                 default=generate_transaction_id, unique=True, editable=False)
    original = models.ForeignKey(Transaction, on_delete=models.PROTECT, related_name="reversal_requests",
                                 verbose_name=_("Transaction"))
    status = models.CharField(_("Status"), max_length=10, choices=Status.choices)
    reason = models.CharField(_("Reason"), max_length=20, choices=Reason.choices)
    details = models.CharField(_("Details"), max_length=500)
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+",
                                     verbose_name=_("Requested by"))
    requested_at = models.DateTimeField(_("Requested at"), auto_now_add=True)
    held_account = models.ForeignKey(BankAccount, on_delete=models.PROTECT, null=True, blank=True,
                                     related_name="+", verbose_name=_("Funds held on"))
    held_amount = models.DecimalField(_("Amount held"), max_digits=12, decimal_places=2, default=0)
    respond_by = models.DateTimeField(_("Recipient must respond by"), null=True, blank=True)
    response = models.CharField(_("Recipient's response"), max_length=12, choices=Response.choices, blank=True)
    response_note = models.CharField(_("Recipient's explanation"), max_length=500, blank=True)
    responded_at = models.DateTimeField(_("Responded at"), null=True, blank=True)
    review_by = models.DateTimeField(_("Bank to decide by"), null=True, blank=True)
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
                                   related_name="+", verbose_name=_("Decided by"))
    decided_at = models.DateTimeField(_("Closed at"), null=True, blank=True)
    decision_note = models.CharField(_("Decision"), max_length=500, blank=True)
    reversal = models.OneToOneField(Transaction, on_delete=models.PROTECT, null=True, blank=True,
                                    related_name="reversal_request", verbose_name=_("Reversal posted"))

    class Meta:
        verbose_name = _("reversal request")
        verbose_name_plural = _("reversal requests")
        ordering = ["-requested_at"]
        indexes = [
            models.Index(fields=["status", "respond_by"], name="revreq_status_respond_idx"),
        ]
        constraints = [
            models.UniqueConstraint(fields=["original"], condition=Q(status__in=["awaiting", "review"]),
                                    name="revreq_one_open_per_txn"),
            models.CheckConstraint(condition=Q(held_amount__gte=0), name="revreq_held_non_negative"),
            models.CheckConstraint(condition=Q(status="reversed", reversal__isnull=False)
                                   | (~Q(status="reversed") & Q(reversal__isnull=True)),
                                   name="revreq_reversal_iff_reversed"),
            models.CheckConstraint(condition=Q(status="awaiting", respond_by__isnull=False) | ~Q(status="awaiting"),
                                   name="revreq_awaiting_has_deadline"),
            models.CheckConstraint(condition=Q(decided_by__isnull=True) | ~Q(decision_note=""),
                                   name="revreq_decision_explained"),
            models.CheckConstraint(condition=Q(response__in=["", "no_response"]) | Q(responded_at__isnull=False),
                                   name="revreq_response_dated"),
        ]

    def __str__(self):
        return self.reference

    @classmethod
    def customer_reasons(cls) -> list[tuple[str, str]]:
        return [(value, label) for value, label in cls.Reason.choices if value != cls.Reason.BANK_ERROR]

    @property
    def is_open(self) -> bool:
        return self.status in self.OPEN_STATUSES

    @property
    def overdue(self) -> bool:
        deadline = self.respond_by if self.status == self.Status.AWAITING_RECIPIENT else self.review_by
        return self.is_open and deadline is not None and deadline < timezone.now()


class NotificationQuerySet(models.QuerySet):
    def for_recipient(self, user_id):
        return self.filter(recipient_id=user_id)

    def unread(self):
        return self.filter(read_at__isnull=True)

    def of_kind(self, kind: str):
        """Only notifications of `kind`; an empty kind means all of them."""
        return self.filter(kind=kind) if kind else self


class Notification(models.Model):
    class Kind(models.TextChoices):
        ALERT = "alert", _("Alert")
        MESSAGE = "message", _("Message")

    class Level(models.TextChoices):
        INFO = "info", _("Information")
        SUCCESS = "success", _("Success")
        WARNING = "warning", _("Warning")
        DANGER = "danger", _("Urgent")

    objects = NotificationQuerySet.as_manager()

    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="notifications",
        verbose_name=_("Recipient"),
    )
    kind = models.CharField(
        max_length=10,
        choices=Kind.choices,
        verbose_name=_("Kind"),
    )
    level = models.CharField(
        max_length=10,
        choices=Level.choices,
        default=Level.INFO,
        verbose_name=_("Level"),
    )
    sender_name = models.CharField(
        max_length=100,
        blank=True,
        default=institution_name,
        verbose_name=_("Sender"),
    )
    title = models.CharField(
        max_length=120,
        verbose_name=_("Title"),
    )
    body = models.TextField(
        max_length=2000,
        verbose_name=_("Message"),
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
        verbose_name=_("Created at"),
    )
    read_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name=_("Read at"),
    )

    class Meta:
        verbose_name = _("notification")
        verbose_name_plural = _("notifications")
        ordering = ["-created_at"]
        indexes = [
            models.Index(
                fields=["recipient", "kind", "read_at", "-created_at"],
                name="notif_user_kind_read_idx",
            ),
        ]

    def __str__(self):
        return f"{self.get_kind_display()}: {self.title}"


class Card(models.Model):
    """A virtual debit card: issued on request to one holder of an account."""

    class Status(models.TextChoices):
        ACTIVE = "active", _("Active")
        FROZEN = "frozen", _("Frozen")
        CANCELLED = "cancelled", _("Cancelled")

    LIVE_STATUSES = (Status.ACTIVE, Status.FROZEN)

    account = models.ForeignKey(BankAccount, on_delete=models.PROTECT, related_name="cards",
                                verbose_name=_("Account"))
    holder = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="cards",
                               verbose_name=_("Card holder"))
    number_ciphertext = models.TextField(_("Encrypted card number"), editable=False)
    number_digest = models.CharField(_("Card number digest"), max_length=64, unique=True, editable=False)
    last4 = models.CharField(_("Last four digits"), max_length=4, editable=False)
    expiry_month = models.PositiveSmallIntegerField(_("Expiry month"))
    expiry_year = models.PositiveSmallIntegerField(_("Expiry year"))
    status = models.CharField(_("Status"), max_length=10, choices=Status.choices, default=Status.ACTIVE)
    issued_at = models.DateTimeField(_("Issued at"), auto_now_add=True)

    class Meta:
        verbose_name = _("card")
        verbose_name_plural = _("cards")
        ordering = ["-issued_at"]
        indexes = [models.Index(fields=["account", "status"], name="card_account_status_idx"),
                   models.Index(fields=["holder", "status"], name="card_holder_status_idx")]
        constraints = [models.UniqueConstraint(fields=["account", "holder"], condition=Q(status__in=["active", "frozen"]),
                                               name="card_one_live_per_holder")]

    def __str__(self):
        return self.masked_number

    def set_number(self, number: str) -> None:
        validate_card_number(number)
        self.number_ciphertext = card_vault.encrypt(number)
        self.number_digest = card_vault.digest(number)
        self.last4 = number[-4:]

    def decrypt_number(self) -> str:
        return card_vault.decrypt(self.number_ciphertext)

    @property
    def masked_number(self) -> str:
        return f"•••• •••• •••• {self.last4}"

    @property
    def expiry(self) -> str:
        return f"{self.expiry_month:02d}/{self.expiry_year % 100:02d}"


class CardDetailsAccess(models.Model):
    """One attempt by a customer to see a card's full details, kept for audit and rate limiting."""

    card = models.ForeignKey(Card, on_delete=models.PROTECT, related_name="detail_accesses", verbose_name=_("Card"))
    customer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+",
                                 verbose_name=_("Customer"))
    succeeded = models.BooleanField(_("Succeeded"))
    ip_address = models.GenericIPAddressField(_("IP address"), null=True, blank=True)
    created_at = models.DateTimeField(_("At"), auto_now_add=True)

    class Meta:
        verbose_name = _("card details access")
        verbose_name_plural = _("card details accesses")
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["customer", "-created_at"], name="card_access_customer_idx")]

    def __str__(self):
        return f"{self.card} · {self.created_at:%Y-%m-%d %H:%M}"


class Beneficiary(models.Model):
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="beneficiaries",
                              verbose_name=_("Owner"))
    recipient = models.ForeignKey(BankAccount, on_delete=models.CASCADE, related_name="+",
                                  verbose_name=_("Recipient"))
    nickname = models.CharField(_("Nickname"), max_length=60)
    created_at = models.DateTimeField(_("Created at"), auto_now_add=True)
    last_used_at = models.DateTimeField(_("Last used at"), null=True, blank=True)

    class Meta:
        verbose_name = _("beneficiary")
        verbose_name_plural = _("beneficiaries")
        ordering = [models.F("last_used_at").desc(nulls_last=True), "nickname"]
        constraints = [
            models.UniqueConstraint(fields=["owner", "recipient"], name="beneficiary_unique_per_owner"),
        ]

    def __str__(self):
        return self.nickname
