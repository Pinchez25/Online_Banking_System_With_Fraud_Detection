import os
from pathlib import Path

from django.urls import reverse_lazy
from django.utils.translation import gettext_lazy as _

BASE_DIR = Path(__file__).resolve().parents[2]

SECRET_KEY = os.getenv("SECRET_KEY")
# Fernet key that encrypts stored card numbers; it also derives the key for their lookup digests.
CARD_ENCRYPTION_KEY = os.getenv("CARD_ENCRYPTION_KEY")


ALLOWED_HOSTS = [host.strip() for host in os.getenv("ALLOWED_HOSTS", "localhost,127.0.0.1").split(",") if host.strip()]
CSRF_TRUSTED_ORIGINS = [origin.strip() for origin in os.getenv("CSRF_TRUSTED_ORIGINS", "").split(",") if origin.strip()]

AUTH_USER_MODEL = 'accounts.User'

INSTITUTION_DEFAULTS = {
    "name": os.getenv("BANK_NAME", "Demo Bank"),
    "legal_notice": os.getenv("BANK_LEGAL_NOTICE", ""),
    "support_email": os.getenv("BANK_SUPPORT_EMAIL", "support@example.com"),
    "support_phone": os.getenv("BANK_SUPPORT_PHONE", "+254 20 000 0000"),
}
BANK_CURRENCY = os.getenv("BANK_CURRENCY", "KES")
TIME_ZONE = os.getenv("TIME_ZONE", "Africa/Nairobi")
LOGIN_URL = reverse_lazy('accounts:login')
LOGIN_REDIRECT_URL = reverse_lazy('bank:dashboard')

INSTALLED_APPS = [
    "channels",
    "unfold",
    "unfold.contrib.filters",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "phonenumber_field",
    'events.apps.EventsConfig',
    'bank.apps.BankConfig',
    'accounts.apps.AccountsConfig',
    'fraud.apps.FraudConfig',
    'loans.apps.LoansConfig',
    'institution.apps.InstitutionConfig',
    # Last, so it sees every model: deletes a stored file once nothing points at it any more.
    'django_cleanup.apps.CleanupConfig',
]


REDIS_URL = os.getenv("REDIS_URL", "redis://127.0.0.1:6380/0")

CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": REDIS_URL,
    }
}

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.locale.LocaleMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    'accounts.middleware.SessionLifetimeMiddleware',
    'accounts.middleware.PrivateResponseMiddleware',

]

ROOT_URLCONF = "Online_Banking_System.urls"

SESSION_IDLE_TIMEOUT_SECONDS = 300
SESSION_ABSOLUTE_TIMEOUT_SECONDS = 8 * 60 * 60
SESSION_TIMEOUT_WARNING_SECONDS = 60
SESSION_SAVE_EVERY_REQUEST = True
SESSION_ENGINE = "django.contrib.sessions.backends.cached_db"
SESSION_EXPIRE_AT_BROWSER_CLOSE = True
SESSION_COOKIE_AGE = SESSION_IDLE_TIMEOUT_SECONDS
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / 'templates']
        ,
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.template.context_processors.i18n",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                'bank.context_processors.shell',
                'institution.context_processors.institution',

            ],
        },
    },
]

TRANSACTION_LIMITS = {
    "D": (10, 1_000_000),
    "W": (10, 1_000_000),
    "T": (10, 1_000_000),
}

LOANS = {
    "ANNUAL_RATE": "0.14",
    "TERMS_MONTHS": (3, 6, 12, 24, 36),
    "MIN_AMOUNT": 1_000,
    "MAX_AMOUNT": 500_000,
}

ALLOW_SELF_APPROVAL = False

TRANSACTIONS_PER_PAGE = 25
EXPORT_PDF_MAX_ROWS = 5_000

WSGI_APPLICATION = "Online_Banking_System.wsgi.application"
ASGI_APPLICATION = "Online_Banking_System.asgi.application"
CHANNEL_LAYERS = {
    "default": {
        "BACKEND": "channels_redis.core.RedisChannelLayer",
        "CONFIG": {
            "hosts": [{
                "address": os.getenv("CHANNEL_REDIS_URL", "redis://127.0.0.1:6380/1"),
                "socket_timeout": 30,
            }],
        },
    },
}

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.getenv("POSTGRES_DB", "bank"),
        "USER": os.getenv("POSTGRES_USER", "postgres"),
        "PASSWORD": os.getenv("POSTGRES_PASSWORD", ""),
        "HOST": os.getenv("POSTGRES_HOST", "localhost"),
        "PORT": os.getenv("POSTGRES_PORT", "5432"),
        "CONN_MAX_AGE": int(os.getenv("DB_CONN_MAX_AGE", "60")),
        "CONN_HEALTH_CHECKS": True,
    }
}

CELERY_BROKER_URL = os.getenv("CELERY_BROKER_URL", "redis://127.0.0.1:6380/2")
CELERY_RESULT_BACKEND = os.getenv("CELERY_RESULT_BACKEND", "redis://127.0.0.1:6380/3")
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TIMEZONE = TIME_ZONE
CELERY_TASK_ACKS_LATE = True
CELERY_WORKER_PREFETCH_MULTIPLIER = 1
CELERY_TASK_ROUTES = {"fraud.tasks.training.*": {"queue": "ml"}}
CELERY_BEAT_SCHEDULE = {
    "relay-outbox": {"task": "events.tasks.relay_outbox", "schedule": 10.0},
    "purge-published-outbox": {"task": "events.tasks.purge_published_outbox", "schedule": 3600.0},
    "escalate-unanswered-reversals": {"task": "bank.tasks.escalate_unanswered_reversals", "schedule": 300.0},
    "expire-unanswered-payments": {"task": "bank.tasks.expire_unanswered_payments", "schedule": 900.0},
    "expire-unanswered-loan-applications": {"task": "loans.tasks.expire_unanswered_loan_applications",
                                            "schedule": 900.0},
}

REVERSALS = {
    "CUSTOMER_WINDOW_DAYS": int(os.getenv("REVERSAL_CUSTOMER_WINDOW_DAYS", "14")),
    "BANK_WINDOW_DAYS": int(os.getenv("REVERSAL_BANK_WINDOW_DAYS", "90")),
    "RESPONSE_HOURS": int(os.getenv("REVERSAL_RESPONSE_HOURS", "48")),
    "REVIEW_DAYS": int(os.getenv("REVERSAL_REVIEW_DAYS", "10")),
    "MAX_OPEN_PER_CUSTOMER": int(os.getenv("REVERSAL_MAX_OPEN_PER_CUSTOMER", "3")),
}

BANK_ACCOUNTS = {
    "MAX_PER_CUSTOMER": int(os.getenv("BANK_ACCOUNTS_MAX_PER_CUSTOMER", "5")),
}

# How long a payment or loan application on a joint account waits for the other holder before it lapses.
JOINT_ACCOUNTS = {
    "CO_SIGN_HOURS": int(os.getenv("JOINT_ACCOUNTS_CO_SIGN_HOURS", "72")),
}

CARD_DETAILS = {
    "MAX_ATTEMPTS_PER_HOUR": int(os.getenv("CARD_DETAILS_MAX_ATTEMPTS_PER_HOUR", "5")),
    "VISIBLE_SECONDS": int(os.getenv("CARD_DETAILS_VISIBLE_SECONDS", "60")),
}

EVENT_BUS = os.getenv("EVENT_BUS", "kafka")
KAFKA_BOOTSTRAP_SERVERS = os.getenv("KAFKA_BOOTSTRAP_SERVERS", "127.0.0.1:9094")
KAFKA_TOPIC_PARTITIONS = int(os.getenv("KAFKA_TOPIC_PARTITIONS", "3"))
KAFKA_CONSUMER_MAX_RETRIES = 3

FRAUD = {
    "PROFILE_REDIS_URL": os.getenv("FRAUD_PROFILE_REDIS_URL", "redis://127.0.0.1:6380/4"),
    "DATASET_PATH": BASE_DIR / "ml" / "data" / "paysim.csv",
    "ARTIFACTS_DIR": BASE_DIR / "ml" / "artifacts",
    "REVIEW_THRESHOLD": 0.5,
    "BLOCK_THRESHOLD": 0.9,
    "MODEL_CACHE_SECONDS": 60,
    "ALERT_EMAIL": os.getenv("FRAUD_ALERT_EMAIL", ""),
    # Cash at or above this must be reported, so deposits kept just under it that add up past it are flagged.
    "CASH_REPORTING_THRESHOLD": int(os.getenv("FRAUD_CASH_REPORTING_THRESHOLD", "1000000")),
}

AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator",
    },
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", },
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator", },
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator", },
]
AUTHENTICATION_BACKENDS = [
    'django.contrib.auth.backends.ModelBackend',
]
LANGUAGE_CODE = "en-GB"

# Phone numbers are validated with the phonenumbers library and stored as E.164 (+254712345678), so
# one number written two ways (0712 345 678, +254712345678) is still one number.
PHONENUMBER_DEFAULT_REGION = os.getenv("PHONENUMBER_DEFAULT_REGION", "KE")
PHONENUMBER_DEFAULT_FORMAT = "INTERNATIONAL"
LANGUAGES = [
    ("en-gb", _("English")),
    ("sw", _("Kiswahili")),
]
LOCALE_PATHS = [BASE_DIR / "locale"]


USE_I18N = True

USE_TZ = False

EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
EMAIL_HOST = os.getenv("EMAIL_HOST", "localhost")
EMAIL_PORT = int(os.getenv("EMAIL_PORT", "25"))
EMAIL_USE_TLS = os.getenv("EMAIL_USE_TLS", "false").lower() in {"1", "true", "yes", "on"}
EMAIL_USE_SSL = os.getenv("EMAIL_USE_SSL", "false").lower() in {"1", "true", "yes", "on"}
EMAIL_HOST_USER = os.getenv("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.getenv("EMAIL_HOST_PASSWORD", "")
EMAIL_TIMEOUT = int(os.getenv("EMAIL_TIMEOUT", "10"))
DEFAULT_FROM_EMAIL = os.getenv("DEFAULT_FROM_EMAIL", "no-reply@example.com")

UNFOLD = {
    "SITE_TITLE": "Online_Banking_System.admin_ui.site_title",
    "SITE_HEADER": "Online_Banking_System.admin_ui.site_title",
    "SITE_SUBHEADER": "Back office",
    "SITE_SYMBOL": "account_balance",
    "SITE_URL": "/",
    "ENVIRONMENT": "Online_Banking_System.admin_ui.environment",
    "DASHBOARD_CALLBACK": "Online_Banking_System.admin_ui.dashboard",
    "COMMAND": {"search_models": True},
    "SIDEBAR": {
        "show_search": True,
        "show_all_applications": True,
        "navigation": "Online_Banking_System.admin_ui.navigation",
    },
}

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / 'staticfiles'



def object_storages(*, endpoint_url: str, access_key: str, secret_key: str) -> dict:
    """The upload stores: private S3 buckets (RustFS in development) whose files are reached only
    through signed URLs that expire."""
    def bucket(name: str, url_seconds: str) -> dict:
        return {"BACKEND": "storages.backends.s3.S3Storage", "OPTIONS": {
            "bucket_name": name,
            "endpoint_url": endpoint_url,
            "access_key": access_key,
            "secret_key": secret_key,
            "region_name": os.getenv("S3_REGION", "us-east-1"),
            "addressing_style": "path",
            "signature_version": "s3v4",
            "default_acl": None,
            "querystring_auth": True,
            "querystring_expire": int(url_seconds),
            "file_overwrite": False,
            "object_parameters": {"CacheControl": "private, no-store"},
        }}

    return {
        "default": bucket(os.getenv("S3_MEDIA_BUCKET", "bank-media"), os.getenv("S3_MEDIA_URL_SECONDS", "900")),
        "kyc": bucket(os.getenv("S3_KYC_BUCKET", "bank-kyc"), os.getenv("S3_KYC_URL_SECONDS", "120")),
    }


# Uploads (profile photos, KYC documents) live in object storage. Static files stay with WhiteNoise,
# which serves them from the app with far-future cache headers, so they need no bucket.
STORAGES = {
    **object_storages(endpoint_url=os.getenv("S3_ENDPOINT_URL", "http://127.0.0.1:9000"),
                      access_key=os.getenv("S3_ACCESS_KEY_ID", ""), secret_key=os.getenv("S3_SECRET_ACCESS_KEY", "")),
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
}
UPLOADS = {
    "MAX_BYTES": int(os.getenv("UPLOAD_MAX_BYTES", str(5 * 1024 * 1024))),
}
DATA_UPLOAD_MAX_MEMORY_SIZE = UPLOADS["MAX_BYTES"] * 4
WHITENOISE_USE_FINDERS = False
WHITENOISE_AUTOREFRESH = False
STATICFILES_DIRS = [
    BASE_DIR / 'static'
]
GRAPH_MODELS = {
    'all_applications': True,
    'graph_models': True,
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "verbose": {
            "format": "[{asctime}] {levelname} [{name}:{lineno}] {message}",
            "style": "{",
        },
        "simple": {
            "format": "{levelname} {message}",
            "style": "{",
        },
    },
    "filters": {
        "require_debug_false": {
            "()": "django.utils.log.RequireDebugFalse",
        },
        "require_debug_true": {
            "()": "django.utils.log.RequireDebugTrue",
        },
    },
    "handlers": {
        "console": {
            "level": "INFO",
            "class": "logging.StreamHandler",
            "formatter": "verbose",
        },
    },
    "root": {
        "handlers": ["console"],
        "level": "INFO",
    },
    "loggers": {
        "django": {
            "handlers": ["console"],
            "level": os.getenv("DJANGO_LOG_LEVEL", "INFO"),
            "propagate": False,
        },
        "django.request": {
            "handlers": ["console"],
            "level": "ERROR",
            "propagate": False,
        },
        "django.server": {
            "handlers": ["console"],
            "level": "INFO",
            "propagate": False,
        },
        "accounts": {
            "handlers": ["console"],
            "level": "INFO",
            "propagate": False,
        },
        **{
            app: {"handlers": ["console"], "level": "INFO", "propagate": False}
            for app in ("bank", "events", "fraud")
        },
    },
}
