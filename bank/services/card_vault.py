"""Card numbers at rest: encrypted with CARD_ENCRYPTION_KEY, plus a keyed digest so a
number can be checked for uniqueness without decrypting every card."""
from __future__ import annotations

import base64
import hashlib
import hmac
from functools import cache

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured


@cache
def _keys(key: str) -> tuple[Fernet, bytes]:
    try:
        fernet = Fernet(key)
    except (TypeError, ValueError) as error:
        raise ImproperlyConfigured("CARD_ENCRYPTION_KEY must be a Fernet key (32 url-safe base64-encoded bytes).") from error
    digest_key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=b"card-number-digest").derive(
        base64.urlsafe_b64decode(key))
    return fernet, digest_key


def _current() -> tuple[Fernet, bytes]:
    return _keys(settings.CARD_ENCRYPTION_KEY or "")


def encrypt(number: str) -> str:
    return _current()[0].encrypt(number.encode()).decode()


def decrypt(token: str) -> str:
    return _current()[0].decrypt(token.encode()).decode()


def digest(number: str) -> str:
    return hmac.new(_current()[1], number.encode(), hashlib.sha256).hexdigest()
