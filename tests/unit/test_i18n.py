from django.conf import settings
from django.http import HttpResponse
from django.middleware.locale import LocaleMiddleware
from django.test import Client, RequestFactory, override_settings
from django.urls import reverse
from django.utils import translation
from django.utils.translation import gettext

from bank.forms import HistoryFilterForm
from bank.models import Transaction


def test_swahili_is_an_available_language():
    assert ("sw", "Kiswahili") in settings.LANGUAGES


def test_browser_language_is_used_when_no_language_cookie_is_set():
    request = RequestFactory().get("/", HTTP_ACCEPT_LANGUAGE="sw-KE,sw;q=0.9,en-GB;q=0.8")
    LocaleMiddleware(lambda request: HttpResponse())(request)

    assert request.LANGUAGE_CODE == "sw"


def test_language_cookie_overrides_browser_preference():
    request = RequestFactory().get("/", HTTP_ACCEPT_LANGUAGE="sw-KE,sw;q=0.9,en-GB;q=0.8")
    request.COOKIES[settings.LANGUAGE_COOKIE_NAME] = "en-gb"
    LocaleMiddleware(lambda request: HttpResponse())(request)

    assert request.LANGUAGE_CODE == "en-gb"


@override_settings(SESSION_ENGINE="django.contrib.sessions.backends.signed_cookies")
def test_language_switch_uses_django_set_language_view_and_cookie():
    response = Client().post(
        reverse("set_language"),
        {"language": "sw", "next": "/accounts/login/"},
    )

    assert response.status_code == 302
    assert response["Location"] == "/accounts/login/"
    assert response.cookies[settings.LANGUAGE_COOKIE_NAME].value == "sw"


def test_swahili_catalogue_translates_a_shell_label():
    with translation.override("sw"):
        assert gettext("Overview") == "Muhtasari"


def test_model_and_form_labels_are_translated():
    with translation.override("sw"):
        assert str(Transaction._meta.get_field("status").verbose_name) == "Hali"
        assert str(Transaction.Status.APPROVED.label) == "Imeidhinishwa"
        assert str(HistoryFilterForm().fields["status"].label) == "Hali"
