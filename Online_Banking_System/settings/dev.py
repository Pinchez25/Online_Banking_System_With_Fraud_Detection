import os

from . import base
from .base import *  # noqa: F403

DEBUG = True
SECRET_KEY = os.getenv("SECRET_KEY", "development-only-secret-key")
CARD_ENCRYPTION_KEY = os.getenv("CARD_ENCRYPTION_KEY", "ZGV2ZWxvcG1lbnQtb25seS1jYXJkLW51bWJlci1rZXk=")
ALLOW_SELF_APPROVAL = os.getenv("ALLOW_SELF_APPROVAL", "false").lower() in {"1", "true", "yes", "on"}
SESSION_COOKIE_SECURE = False
CSRF_COOKIE_SECURE = False
EMAIL_HOST = os.getenv("EMAIL_HOST", "127.0.0.1")
EMAIL_PORT = int(os.getenv("EMAIL_PORT", "1025"))
EMAIL_USE_TLS = False
EMAIL_USE_SSL = False
STORAGES = {
    **base.object_storages(
        endpoint_url=os.getenv("S3_ENDPOINT_URL", "http://127.0.0.1:9000"),
        access_key=os.getenv("S3_ACCESS_KEY_ID") or os.getenv("RUSTFS_ACCESS_KEY", "rustfs-dev"),
        secret_key=os.getenv("S3_SECRET_ACCESS_KEY") or os.getenv("RUSTFS_SECRET_KEY", "rustfs-dev-secret"),
    ),
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}
WHITENOISE_USE_FINDERS = True
WHITENOISE_AUTOREFRESH = True
