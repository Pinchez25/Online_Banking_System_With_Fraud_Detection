import importlib
import sys

import pytest

PROFILE = "Online_Banking_System.settings.prod"
REQUIRED = {"SECRET_KEY": "x", "CARD_ENCRYPTION_KEY": "k", "ALLOWED_HOSTS": "bank.example",
            "EMAIL_HOST": "smtp.example", "EMAIL_PORT": "587"}


def load_prod(monkeypatch, env):
    for name in REQUIRED:
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delitem(sys.modules, PROFILE, raising=False)
    return importlib.import_module(PROFILE)


@pytest.mark.parametrize("missing", sorted(REQUIRED))
def test_production_refuses_to_start_without_its_required_settings(monkeypatch, missing):
    with pytest.raises(KeyError, match=missing):
        load_prod(monkeypatch, {k: v for k, v in REQUIRED.items() if k != missing})


def test_production_is_hardened(monkeypatch):
    prod = load_prod(monkeypatch, REQUIRED)
    assert (prod.DEBUG, prod.SESSION_COOKIE_SECURE, prod.SECURE_SSL_REDIRECT, prod.ALLOW_SELF_APPROVAL) == (
        False, True, True, False)
    assert (prod.EMAIL_HOST, prod.EMAIL_PORT, prod.ALLOWED_HOSTS) == ("smtp.example", 587, ["bank.example"])
