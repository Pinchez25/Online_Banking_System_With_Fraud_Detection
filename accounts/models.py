import uuid
from datetime import date

from django.contrib.auth.models import AbstractUser
from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_cleanup import cleanup
from phonenumber_field.modelfields import PhoneNumberField

from accounts.uploads import kyc_document_path, kyc_storage, profile_photo_path
from bank.products import AccountType


class User(AbstractUser):
    """A person who signs in: a customer, who may hold several bank accounts, or a member of staff."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    email = models.EmailField(_("Email"), unique=True)
    is_blocked = models.BooleanField(_("Blocked"), default=False,
                                     help_text=_("Pauses money leaving every account this customer holds."))
    session_key = models.CharField(max_length=40, blank=True, default="", editable=False,
                                   help_text=_("The only session allowed to stay signed in."))
    deactivated_at = models.DateTimeField(_("Deactivated"), null=True, blank=True, editable=False)

    USERNAME_FIELD = 'email'
    REQUIRED_FIELDS = ['username']

    class Meta:
        db_table = "auth_user"
        verbose_name = _("customer")
        verbose_name_plural = _("customers")

    def __str__(self):
        return self.username

    @property
    def kyc_status(self) -> str | None:
        """The status of this customer's KYC record, or None before they submit one."""
        kyc = getattr(self, "kyc", None)
        return kyc.status if kyc else None

    @property
    def is_verified(self) -> bool:
        return self.kyc_status == KYC.Status.APPROVED

    def can_approve_transactions(self):
        return (
            self.is_active
            and not self.is_blocked
            and (self.is_staff or self.has_perm("bank.approve_transaction"))
        )

    def deactivate(self):
        self.is_active = False
        self.deactivated_at = self.deactivated_at or timezone.now()
        self.save(update_fields=["is_active", "deactivated_at"])


class Profile(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name="profile",
        verbose_name=_("Customer"),
    )
    first_name = models.CharField(_("First Name"), max_length=50, blank=True, default="")
    last_name = models.CharField(_("Last Name"), max_length=50, blank=True, default="")
    profile_image = models.FileField(_("Photo"), blank=True, upload_to=profile_photo_path)
    address = models.CharField(_("Address"), max_length=50, null=True, blank=True)
    city = models.CharField(_("City"), max_length=50, null=True, blank=True)
    postal_code = models.CharField(_("Postal Code"), max_length=50, null=True, blank=True)
    created = models.DateTimeField(_("Created"), auto_now_add=True)
    updated = models.DateTimeField(_("Updated"), auto_now=True)

    def __str__(self):
        return self.user.username

    @property
    def phone_number(self):
        """The primary contact's number. Change it with accounts.services.save_primary_contact."""
        return next((contact.contact_value for contact in self.contacts.all() if contact.is_primary), None)

    def get_profile_image(self):
        return self.profile_image.url if self.profile_image else None

    class Meta:
        db_table = "profile"
        verbose_name = _("profile")
        verbose_name_plural = _("profiles")
        ordering = ["-created"]


class MemberContact(models.Model):
    """A phone number a customer can be reached on. One per profile is primary; a number belongs to one
    customer, and is confirmed once its owner enters a one-time code sent to it."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, related_name="contacts", verbose_name=_("Profile"))
    contact_value = PhoneNumberField(_("Contact value"), unique=True, error_messages={
        "unique": _("This phone number belongs to another customer.")})
    confirmed = models.BooleanField(_("Confirmed"), default=False)
    valid = models.BooleanField(_("Valid"), default=True)
    active = models.BooleanField(_("Active"), default=True)
    is_primary = models.BooleanField(_("Primary"), default=False)
    created = models.DateTimeField(_("Created"), auto_now_add=True)
    updated = models.DateTimeField(_("Updated"), auto_now=True)

    class Meta:
        verbose_name = _("member contact")
        verbose_name_plural = _("member contacts")
        ordering = ["-is_primary", "created", "id"]
        constraints = [models.UniqueConstraint(fields=["profile"], condition=models.Q(is_primary=True),
                                                name="member_contact_one_primary")]

    def __str__(self):
        return str(self.contact_value)


class OTP(models.Model):
    """A one-time code that confirms a contact. Only the newest unused, unexpired code counts."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    contact = models.ForeignKey(MemberContact, on_delete=models.CASCADE, related_name="otps",
                                verbose_name=_("Contact"))
    code = models.CharField(_("Code"), max_length=6)
    attempts = models.PositiveSmallIntegerField(_("Attempts"), default=0)
    created = models.DateTimeField(_("Created"), auto_now_add=True)
    expires_at = models.DateTimeField(_("Expires"))
    used_at = models.DateTimeField(_("Used"), null=True, blank=True)

    class Meta:
        verbose_name = _("one-time password")
        verbose_name_plural = _("one-time passwords")
        ordering = ["-created"]

    def __str__(self):
        return f"{self.contact} · {self.created:%Y-%m-%d %H:%M}"


class NextOfKin(models.Model):
    RELATIONSHIP_CHOICES = (
        ("parent", _("Parent")),
        ("spouse", _("Spouse")),
        ("child", _("Child")),
        ("sibling", _("Sibling")),
        ("other", _("Other")),
    )

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    profile = models.ForeignKey(
        Profile,
        on_delete=models.CASCADE,
        related_name="next_of_kin",
        verbose_name=_("Profile"),
    )
    full_name = models.CharField(_("Full Name"), max_length=100)
    relationship = models.CharField(_("Relationship"), max_length=20, choices=RELATIONSHIP_CHOICES)
    phone_number = PhoneNumberField(_("Phone Number"))
    email = models.EmailField(_("Email"), blank=True)
    created = models.DateTimeField(_("Created"), auto_now_add=True)
    updated = models.DateTimeField(_("Updated"), auto_now=True)

    class Meta:
        verbose_name = _("next of kin")
        verbose_name_plural = _("next of kin")
        ordering = ["created", "id"]

    def __str__(self):
        return f"{self.full_name} ({self.get_relationship_display()})"


ADULT_AGE = 18


def validate_adult(born: date) -> None:
    today = date.today()
    age = today.year - born.year - ((today.month, today.day) < (born.month, born.day))
    if age < ADULT_AGE:
        raise ValidationError(_("You must be at least %(age)d years old to open an account.") % {"age": ADULT_AGE})


@cleanup.ignore
class KYC(models.Model):
    """What a customer tells the bank about themselves before it opens an account (know your customer),
    and the bank's review of it. Contact details live on the Profile. Its documents are never deleted
    automatically, not even when replaced: identity records are kept for as long as the law requires."""

    class Status(models.TextChoices):
        SUBMITTED = "submitted", _("Under review")
        CHANGES_REQUESTED = "changes", _("Changes requested")
        APPROVED = "approved", _("Verified")
        REJECTED = "rejected", _("Rejected")

    class IdType(models.TextChoices):
        NATIONAL_ID = "national_id", _("National ID")
        PASSPORT = "passport", _("Passport")
        ALIEN_ID = "alien_id", _("Alien ID")

    class SourceOfFunds(models.TextChoices):
        SALARY = "salary", _("Salary")
        BUSINESS = "business", _("Business income")
        SAVINGS = "savings", _("Savings or investments")
        REMITTANCES = "remittances", _("Gifts or remittances")
        PENSION = "pension", _("Pension")
        OTHER = "other", _("Other")

    class Income(models.TextChoices):
        UNDER_50K = "under_50k", _("Under 50,000 a month")
        UP_TO_100K = "50k_100k", _("50,000 to 100,000 a month")
        UP_TO_500K = "100k_500k", _("100,000 to 500,000 a month")
        OVER_500K = "over_500k", _("Over 500,000 a month")

    class Risk(models.TextChoices):
        LOW = "low", _("Low")
        MEDIUM = "medium", _("Medium")
        HIGH = "high", _("High")

    OPEN_STATUSES = (Status.SUBMITTED, Status.CHANGES_REQUESTED)

    user = models.OneToOneField(User, on_delete=models.PROTECT, related_name="kyc", verbose_name=_("Customer"))
    id_type = models.CharField(_("ID document"), max_length=12, choices=IdType.choices, default=IdType.NATIONAL_ID)
    id_number = models.CharField(_("ID number"), max_length=20,
                                 validators=[RegexValidator(r"^[A-Z0-9]{6,20}$", _("Use letters and digits only."))])
    kra_pin = models.CharField(_("KRA PIN"), max_length=11, validators=[
        RegexValidator(r"^[AP]\d{9}[A-Z]$", _("A KRA PIN looks like A123456789B."))])
    date_of_birth = models.DateField(_("Date of birth"), validators=[validate_adult])
    occupation = models.CharField(_("Occupation"), max_length=100)
    employer = models.CharField(_("Employer or business"), max_length=100, blank=True)
    source_of_funds = models.CharField(_("Main source of funds"), max_length=12, choices=SourceOfFunds.choices)
    monthly_income = models.CharField(_("Monthly income"), max_length=10, choices=Income.choices)
    id_front = models.FileField(_("ID document, front"), upload_to=kyc_document_path, storage=kyc_storage, blank=True)
    id_back = models.FileField(_("ID document, back"), upload_to=kyc_document_path, storage=kyc_storage, blank=True)
    selfie = models.FileField(_("Photo holding the ID"), upload_to=kyc_document_path, storage=kyc_storage, blank=True)
    is_pep = models.BooleanField(_("Politically exposed person"), default=False, help_text=_(
        "Holds, or recently held, a prominent public office, or is a close family member or associate of someone "
        "who does."))
    first_account_type = models.CharField(_("First account"), max_length=10, choices=AccountType.choices,
                                          default=AccountType.SAVINGS)
    status = models.CharField(_("Status"), max_length=10, choices=Status.choices, default=Status.SUBMITTED)
    submitted_at = models.DateTimeField(_("Submitted"), default=timezone.now)
    risk_rating = models.CharField(_("Risk rating"), max_length=6, choices=Risk.choices, blank=True)
    reviewed_by = models.ForeignKey(User, on_delete=models.PROTECT, null=True, blank=True, related_name="+",
                                    verbose_name=_("Reviewed by"))
    reviewed_at = models.DateTimeField(_("Reviewed"), null=True, blank=True)
    review_note = models.CharField(_("Note to the customer"), max_length=500, blank=True)

    class Meta:
        verbose_name = _("KYC record")
        verbose_name_plural = _("KYC records")
        ordering = ["submitted_at"]
        indexes = [models.Index(fields=["status", "submitted_at"], name="kyc_status_submitted_idx")]
        constraints = [
            models.UniqueConstraint(fields=["id_type", "id_number"], name="kyc_unique_id_document"),
            models.UniqueConstraint(fields=["kra_pin"], name="kyc_unique_kra_pin"),
            models.CheckConstraint(condition=models.Q(status__in=["submitted", "changes"]) | models.Q(
                reviewed_at__isnull=False), name="kyc_decision_dated"),
            models.CheckConstraint(condition=~models.Q(status="approved") | ~models.Q(risk_rating=""),
                                   name="kyc_approved_is_rated"),
        ]

    def __str__(self):
        return f"{self.user} · {self.get_status_display()}"

    @property
    def is_open(self) -> bool:
        return self.status in self.OPEN_STATUSES

    @property
    def suggested_risk(self) -> str:
        """Politically exposed people and the top income band start high, as anti-money-laundering rules expect."""
        if self.is_pep:
            return self.Risk.HIGH
        return self.Risk.MEDIUM if self.monthly_income == self.Income.OVER_500K else self.Risk.LOW
