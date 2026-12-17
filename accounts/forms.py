from django import forms
from django.contrib.auth.forms import AuthenticationForm, UserCreationForm
from django.core.exceptions import ValidationError
from django.forms import inlineformset_factory
from django.utils.translation import gettext_lazy as _
from phonenumber_field.formfields import PhoneNumberField

from loans.services import has_open_loan

from .models import KYC, NextOfKin, Profile, User
from .services import PHONE_TAKEN, phone_in_use
from .uploads import DOCUMENT_ACCEPT, DOCUMENT_MAX_SIDE, IMAGE_ACCEPT, clean_document, clean_image

PHONE_INVALID = _("Enter a phone number such as +254712345678.")
PHONE_ATTRS = {"type": "tel", "autocomplete": "tel", "placeholder": "+254712345678"}


class AccountRegistrationForm(UserCreationForm):
    """Signs a customer up; relies on UserCreationForm for password validation and hashing.
    Identity checks come afterwards, through the KYC form."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name in ("first_name", "last_name", "email"):
            self.fields[name].required = True

    class Meta(UserCreationForm.Meta):
        model = User
        fields = ("username", "first_name", "last_name", "email")


class KYCForm(forms.ModelForm):
    """Identity, tax and source-of-funds details with the ID document and a photo of the customer
    holding it, plus where the customer lives (kept on their Profile)."""

    CONTACT_FIELDS = ("phone_number", "address", "city", "postal_code")

    phone_number = PhoneNumberField(label=_("Phone number"), widget=forms.TextInput(PHONE_ATTRS),
                                    error_messages={"invalid": PHONE_INVALID})
    address = forms.CharField(label=_("Residential address"), max_length=50)
    city = forms.CharField(label=_("Town or city"), max_length=50)
    postal_code = forms.CharField(label=_("Postal code"), max_length=50, required=False)
    id_front = forms.FileField(label=_("ID document, front"), required=False, help_text=_(
        "A clear photo or scan (JPEG, PNG, WebP or PDF)."), widget=forms.ClearableFileInput(
        attrs={"accept": DOCUMENT_ACCEPT}))
    id_back = forms.FileField(label=_("ID document, back"), required=False, help_text=_(
        "Not needed for a passport."), widget=forms.ClearableFileInput(attrs={"accept": DOCUMENT_ACCEPT}))
    selfie = forms.FileField(label=_("Photo of you holding the ID"), required=False, help_text=_(
        "Your face and the document should both be clear."), widget=forms.ClearableFileInput(
        attrs={"accept": IMAGE_ACCEPT, "capture": "user"}))
    declaration = forms.BooleanField(label=_("The details I've given are true and complete."))

    DOCUMENT_FIELDS = ("id_front", "id_back", "selfie")

    class Meta:
        model = KYC
        fields = ("id_type", "id_number", "date_of_birth", "kra_pin", "occupation", "employer",
                  "source_of_funds", "monthly_income", "is_pep", "first_account_type")
        widgets = {"date_of_birth": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
                   "first_account_type": forms.RadioSelect}
        labels = {"is_pep": _("I am a politically exposed person, or a close relative or associate of one.")}

    def __init__(self, *args, profile=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.profile = profile
        if profile is not None and not self.is_bound:
            for name in self.CONTACT_FIELDS:
                self.initial.setdefault(name, getattr(profile, name) or "")

    def _document(self, name: str, *, clean, needed: bool):
        upload = self.files.get(name)
        if upload:
            return clean(upload)
        if needed and not getattr(self.instance, name):
            raise ValidationError(_("Upload this document."), code="required")
        return None

    def clean_id_front(self):
        return self._document("id_front", clean=clean_document, needed=True)

    def clean_selfie(self):
        return self._document("selfie", clean=lambda upload: clean_image(upload, max_side=DOCUMENT_MAX_SIDE),
                              needed=True)

    def clean_id_back(self):
        # Checked in clean(), once the document type is known.
        return self._document("id_back", clean=clean_document, needed=False)

    def clean(self):
        data = super().clean()
        if (data.get("id_type") and data["id_type"] != KYC.IdType.PASSPORT and not data.get("id_back")
                and not self.instance.id_back and "id_back" not in self.errors):
            self.add_error("id_back", ValidationError(_("Upload the back of the document."), code="required"))
        return data

    def clean_phone_number(self):
        phone = self.cleaned_data["phone_number"]
        if self.profile is not None and phone_in_use(phone, by_other_than=self.profile.user):
            raise ValidationError(PHONE_TAKEN, code="unique")
        return phone

    def clean_id_number(self):
        return self.cleaned_data["id_number"].replace(" ", "").upper()

    def clean_kra_pin(self):
        return self.cleaned_data["kra_pin"].strip().upper()

    def split(self) -> tuple[dict, dict]:
        """The cleaned data as (KYC fields, Profile contact fields)."""
        data = self.cleaned_data
        documents = {name: data[name] for name in self.DOCUMENT_FIELDS if data.get(name)}
        return ({**{name: data[name] for name in self.Meta.fields}, **documents},
                {name: data[name] for name in self.CONTACT_FIELDS})


class AccountUpdateForm(forms.ModelForm):
    """Lets a customer edit their own sign-in details. Identity details change through KYC."""

    class Meta:
        model = User
        fields = ("username", "email")


class ProfileUpdateForm(forms.ModelForm):
    PHOTO_SIDE = 300
    phone_number = PhoneNumberField(label=_("Phone number"), required=False, widget=forms.TextInput(PHONE_ATTRS),
                                    error_messages={"invalid": PHONE_INVALID})

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["first_name"].required = True
        self.fields["last_name"].required = True
        self.fields["profile_image"].widget.attrs["accept"] = IMAGE_ACCEPT
        if not self.is_bound:
            self.initial["phone_number"] = self.instance.phone_number or ""

    def clean_phone_number(self):
        phone = self.cleaned_data["phone_number"]
        if phone and phone_in_use(phone, by_other_than=self.instance.user):
            raise ValidationError(PHONE_TAKEN, code="unique")
        return phone

    def clean_profile_image(self):
        upload = self.files.get("profile_image")
        if upload:
            return clean_image(upload, max_side=self.PHOTO_SIDE)
        return self.cleaned_data["profile_image"]

    class Meta:
        model = Profile
        fields = (
            "first_name",
            "last_name",
            "profile_image",
            "phone_number",
            "address",
            "city",
            "postal_code",
        )
        labels = {"postal_code": _("Postal code")}


class OTPVerificationForm(forms.Form):
    code = forms.RegexField(label=_("Verification code"), regex=r"^\d{6}$", max_length=6,
                            widget=forms.TextInput(attrs={"inputmode": "numeric", "autocomplete": "one-time-code"}),
                            error_messages={"invalid": _("Enter the six-digit code.")})


class NextOfKinForm(forms.ModelForm):
    class Meta:
        model = NextOfKin
        fields = ("full_name", "relationship", "phone_number", "email")
        widgets = {"phone_number": forms.TextInput(PHONE_ATTRS)}
        error_messages = {"phone_number": {"invalid": PHONE_INVALID}}


NextOfKinFormSet = inlineformset_factory(
    Profile,
    NextOfKin,
    form=NextOfKinForm,
    extra=1,
    can_delete=True,
)


class AccountDeactivationForm(forms.Form):
    password = forms.CharField(
        label=_("Confirm your password"),
        strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "current-password"}),
    )
    confirm = forms.BooleanField(label=_("I understand my account will be deactivated"))

    def __init__(self, *args, user, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)

    def clean_password(self):
        password = self.cleaned_data["password"]
        if not self.user.check_password(password):
            raise ValidationError(_("The password you entered is incorrect."))
        return password

    def clean(self):
        cleaned = super().clean()
        if has_open_loan(self.user):
            raise ValidationError(_("Repay your loan, or withdraw your loan application, before closing your account."))
        return cleaned


class CustomAuthenticationForm(AuthenticationForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["username"].label = _("Email")
