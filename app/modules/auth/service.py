import hashlib
import secrets


def hash_key(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def generate_key() -> str:
    return "wt_" + secrets.token_urlsafe(32)
