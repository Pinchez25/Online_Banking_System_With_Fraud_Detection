import importlib
import sys

import pytest

PROFILE = "Online_Banking_System.settings.prod"
REQUIRED = {"SECRET_KEY": "x", "CARD_ENCRYPTION_KEY": "k", "ALLOWED_HOSTS": "bank.example",
            "EMAIL_HOST": "smtp.example", "EMAIL_PORT": "587", "S3_ENDPOINT_URL": "https://s3.example",
            "S3_ACCESS_KEY_ID": "id", "S3_SECRET_ACCESS_KEY": "secret"}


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


def test_production_keeps_uploads_in_private_buckets_and_static_files_in_the_app(monkeypatch):
    storages = load_prod(monkeypatch, REQUIRED).STORAGES
    for name, bucket in (("default", "bank-media"), ("kyc", "bank-kyc")):
        options = storages[name]["OPTIONS"]
        assert storages[name]["BACKEND"] == "storages.backends.s3.S3Storage"
        assert (options["bucket_name"], options["endpoint_url"], options["querystring_auth"], options["default_acl"]) == (
            bucket, "https://s3.example", True, None)
    assert storages["kyc"]["OPTIONS"]["querystring_expire"] < storages["default"]["OPTIONS"]["querystring_expire"]
    assert storages["staticfiles"]["BACKEND"].startswith("whitenoise.")
