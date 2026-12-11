import uuid

from django.contrib.auth.models import AbstractUser
from django.core.validators import MaxValueValidator
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _


class User(AbstractUser):
    """A person who signs in: a customer, who may hold several bank accounts, or a member of staff."""

    class Status(models.TextChoices):
        PENDING = "pending", _("Application under review")
        ACTIVE = "active", _("Active")
        REJECTED = "rejected", _("Application rejected")

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    email = models.EmailField(_("Email"), unique=True)
    national_id = models.IntegerField(
        _("National ID"),
        unique=True,
        null=True,
        blank=True,
        validators=[MaxValueValidator(99999999, message=_("Invalid National ID"))],
    )
    status = models.CharField(_("Status"), max_length=10, choices=Status.choices, default=Status.PENDING)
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
    profile_image = models.ImageField(
        _("Image"),
        null=True,
        blank=True,
        upload_to="profile_images",
        default="default.png",
    )
    phone_number = models.CharField(_("Phone Number"), max_length=50, null=True, blank=True)
    address = models.CharField(_("Address"), max_length=50, null=True, blank=True)
    city = models.CharField(_("City"), max_length=50, null=True, blank=True)
    postal_code = models.CharField(_("Postal Code"), max_length=50, null=True, blank=True)
    created = models.DateTimeField(_("Created"), auto_now_add=True)
    updated = models.DateTimeField(_("Updated"), auto_now=True)

    def __str__(self):
        return self.user.username

    def get_profile_image(self):
        return self.profile_image.url if self.profile_image else None

    class Meta:
        db_table = "profile"
        verbose_name = _("profile")
        verbose_name_plural = _("profiles")
        ordering = ["-created"]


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
    phone_number = models.CharField(_("Phone Number"), max_length=50)
    email = models.EmailField(_("Email"), blank=True)
    created = models.DateTimeField(_("Created"), auto_now_add=True)
    updated = models.DateTimeField(_("Updated"), auto_now=True)

    class Meta:
        verbose_name = _("next of kin")
        verbose_name_plural = _("next of kin")
        ordering = ["created", "id"]

    def __str__(self):
        return f"{self.full_name} ({self.get_relationship_display()})"
