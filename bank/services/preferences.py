"""What the settings page shows. These preferences are not stored yet: the page displays these defaults."""
from django.conf import settings
from django.utils.text import format_lazy
from django.utils.translation import gettext_lazy as _

from institution.services import format_money


def settings_page_context() -> dict:
    return {
        "notification_settings": [
            {"label": _("Transaction alerts"), "hint": _("Get notified for every debit or credit"), "enabled": True},
            {
                "label": _("Low balance warnings"),
                "enabled": True,
                "hint": format_lazy(
                    _("Alert when balance drops below {amount}"),
                    amount=format_money(5000, places=0),
                ),
            },
            {"label": _("Marketing emails"), "hint": _("Product news, offers and surveys"), "enabled": False},
            {"label": _("SMS notifications"), "hint": _("Mirror alerts to your registered phone number"),
             "enabled": True},
        ],
        "security": {"password_changed": _("N/A"), "two_factor_enabled": False, "biometric_enabled": False},
        "preferences": {"currency": settings.BANK_CURRENCY, "statement_delivery": "Email"},
    }
