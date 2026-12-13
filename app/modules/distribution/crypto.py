"""Platform tokens are stored encrypted (Fernet: AES-128-CBC + HMAC-SHA256) with a key derived from DISTRIBUTION_TOKEN_KEY.
A database dump alone cannot post to any account."""
import base64
import hashlib
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken

from app.core.config import get_settings


class TokenKeyError(RuntimeError):
    """Missing key, or a token encrypted with a different key (the account must be reconnected)."""


def _fernet() -> Fernet:
    secret = get_settings().distribution_token_key
    if len(secret) < 32:
        raise TokenKeyError("DISTRIBUTION_TOKEN_KEY must be at least 32 characters")
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(b"distribution-tokens|" + secret.encode()).digest()))


def seal(value: Optional[str]) -> Optional[str]:
    return _fernet().encrypt(value.encode()).decode() if value else None


def unseal(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    try:
        return _fernet().decrypt(value.encode()).decode()
    except InvalidToken as e:
        raise TokenKeyError("stored token cannot be decrypted with the current key") from e
