"""Admin sign-in for one owner account: the owner's email, a TOTP code from an authenticator app, then a server-side session.
With ADMIN_EMAIL_CODE=true an emailed one-time code comes before the TOTP step.
State is in MongoDB so it is shared by every API worker. Tokens and codes are stored only as hashes."""
import base64
import hashlib
import hmac
import re
import secrets
import struct
import time
from datetime import timedelta
from typing import Optional

from pymongo.errors import DuplicateKeyError

from app.core.config import get_settings
from app.core.database import ADMIN_ATTEMPTS, ADMIN_SESSIONS, ADMIN_TOTP, utcnow
from app.modules.admin_auth.mail import send_sign_in_code

MAIL_CODE_SECONDS = 10 * 60
PENDING_SECONDS = 5 * 60
SHORT_SESSION_SECONDS = 8 * 3600
LONG_SESSION_SECONDS = 30 * 86_400
MAX_CODE_TRIES = 5
WINDOW = timedelta(minutes=15)
FAIL_LIMITS = (5, 30)     # wrong attempts: per address, in total
SEND_LIMITS = (5, 20)     # email step (code emails, when they are on): per address, in total
DAY = timedelta(days=1)
DAY_LIMIT = 30            # without the emailed code: wrong authenticator codes for the owner per day, from anywhere
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def configured() -> bool:
    s = get_settings()
    mail = bool(s.resend_api_key and s.mail_from) or s.auth_log_codes
    return bool(s.admin_email and s.admin_totp_secret and len(s.auth_secret) >= 32 and (mail or not s.admin_email_code))


def _mac(text: str) -> str:
    return hmac.new(get_settings().auth_secret.encode(), text.encode(), hashlib.sha256).hexdigest()


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _owner() -> str:
    return get_settings().admin_email.strip().lower()


def _fingerprint() -> str:
    """Changing the email, authenticator or secret signs every session out."""
    return _mac(f"{_owner()}|{get_settings().admin_totp_secret}")


def totp(secret: str, step: int) -> str:
    """RFC 6238 (SHA-1, 30 s, 6 digits), the format authenticator apps use."""
    clean = re.sub(r"[\s=]", "", secret).upper()
    key = base64.b32decode(clean + "=" * (-len(clean) % 8))
    mac = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    offset = mac[-1] & 0xF
    return f"{(struct.unpack('>I', mac[offset:offset + 4])[0] & 0x7FFFFFFF) % 1_000_000:06d}"


def totp_step(secret: str, code: str) -> Optional[int]:
    """The matching time step (one step of clock drift allowed), or None."""
    if not re.fullmatch(r"[0-9]{6}", code):
        return None
    current = int(time.time() // 30)
    return next((s for s in (current - 1, current, current + 1) if hmac.compare_digest(totp(secret, s), code)), None)


async def _reserve(db, bucket: str, ip: str, limits, span: timedelta = WINDOW) -> Optional[str]:
    """Records an attempt BEFORE it is judged, so parallel requests cannot slip past the limit. None = blocked."""
    now = utcnow()
    attempt = secrets.token_hex(12)
    await db[ADMIN_ATTEMPTS].insert_one({"_id": attempt, "bucket": bucket, "ip": ip, "at": now, "expires_at": now + span})
    window = {"bucket": bucket, "at": {"$gt": now - span}}
    mine = await db[ADMIN_ATTEMPTS].count_documents({**window, "ip": ip})
    total = await db[ADMIN_ATTEMPTS].count_documents(window)
    if mine > limits[0] or total > limits[1]:
        await db[ADMIN_ATTEMPTS].delete_one({"_id": attempt})
        return None
    return attempt


async def _issue(db, kind: str, seconds: int, **extra) -> str:
    token = secrets.token_urlsafe(32)
    await db[ADMIN_SESSIONS].insert_one({"_id": _hash(token), "kind": kind, "fp": _fingerprint(), "tries": 0,
                                         "expires_at": utcnow() + timedelta(seconds=seconds), **extra})
    return token


def _live(kind: str, token: str) -> dict:
    return {"_id": _hash(token), "kind": kind, "fp": _fingerprint(), "expires_at": {"$gt": utcnow()}}


async def _try(db, kind: str, token: str) -> Optional[dict]:
    """Counts one try against a challenge or pending token (atomic). None = unknown, expired or used up."""
    return await db[ADMIN_SESSIONS].find_one_and_update(
        {**_live(kind, token), "tries": {"$lt": MAX_CODE_TRIES}}, {"$inc": {"tries": 1}}, return_document=True)


async def send_code(db, email: str, remember: bool, previous: str, ip: str) -> dict:
    if not configured():
        return {"status": "not_configured"}
    email = email.strip()
    if not EMAIL_RE.match(email):
        return {"status": "bad_email"}
    if await _reserve(db, "send", ip, SEND_LIMITS) is None:
        return {"status": "locked"}
    if previous:
        await db[ADMIN_SESSIONS].delete_one({"_id": _hash(previous), "kind": "mail"})
    # An unknown address gets the same answer and a challenge no code can open, so the form does not reveal the admin.
    owner = hmac.compare_digest(email.lower().encode(), _owner().encode())
    if not get_settings().admin_email_code:
        return {"status": "totp", "pending": await _issue(db, "pending", PENDING_SECONDS, remember=remember, owner=owner)}
    code = f"{secrets.randbelow(1_000_000):06d}"
    nonce = secrets.token_hex(12)
    challenge = await _issue(db, "mail", MAIL_CODE_SECONDS, remember=remember, nonce=nonce,
                             code_mac=_mac(f"mail|{nonce}|{code}") if owner else None)
    if owner and not await send_sign_in_code(_owner(), code):
        await db[ADMIN_SESSIONS].delete_one({"_id": _hash(challenge)})
        return {"status": "mail_failed"}
    return {"status": "sent", "challenge": challenge}


async def verify_mail_code(db, challenge: str, code: str, ip: str) -> dict:
    if not configured():
        return {"status": "not_configured"}
    attempt = await _reserve(db, "fail", ip, FAIL_LIMITS)
    if attempt is None:
        return {"status": "locked"}
    row = await _try(db, "mail", challenge)
    if row is None:
        return {"status": "expired"}
    if not (row["code_mac"] and hmac.compare_digest(_mac(f"mail|{row['nonce']}|{code}"), row["code_mac"])):
        left = MAX_CODE_TRIES - row["tries"]
        if left <= 0:
            await db[ADMIN_SESSIONS].delete_one({"_id": row["_id"]})
            return {"status": "locked"}
        return {"status": "wrong", "tries_left": left}
    if (await db[ADMIN_SESSIONS].delete_one({"_id": row["_id"]})).deleted_count != 1:   # single use
        return {"status": "expired"}
    await db[ADMIN_ATTEMPTS].delete_one({"_id": attempt})
    return {"status": "ok", "pending": await _issue(db, "pending", PENDING_SECONDS, remember=row["remember"])}


async def verify_totp(db, pending: str, code: str, ip: str) -> dict:
    if not configured():
        return {"status": "not_configured"}
    attempt = await _reserve(db, "fail", ip, FAIL_LIMITS)
    if attempt is None:
        return {"status": "locked"}
    row = await _try(db, "pending", pending)
    if row is None:
        return {"status": "expired"}
    owner = row.get("owner", True)      # False: a wrong email was typed; answered like a wrong code
    daily = None
    if owner and not get_settings().admin_email_code:
        daily = await _reserve(db, "totp_day", "any", (DAY_LIMIT, DAY_LIMIT), DAY)
        if daily is None:
            return {"status": "locked"}
    step = totp_step(get_settings().admin_totp_secret, code.strip()) if owner else None
    if step is None:
        return {"status": "wrong"}
    try:   # an authenticator code works once: only a newer time step is accepted
        await db[ADMIN_TOTP].update_one({"_id": "owner", "step": {"$lt": step}}, {"$set": {"step": step}}, upsert=True)
    except DuplicateKeyError:
        return {"status": "wrong"}
    if (await db[ADMIN_SESSIONS].delete_one({"_id": row["_id"]})).deleted_count != 1:
        return {"status": "expired"}
    await db[ADMIN_ATTEMPTS].delete_many({"bucket": "fail", "ip": ip})
    if daily:
        await db[ADMIN_ATTEMPTS].delete_one({"_id": daily})
    seconds = LONG_SESSION_SECONDS if row["remember"] else SHORT_SESSION_SECONDS
    return {"status": "ok", "session": await _issue(db, "session", seconds), "max_age": seconds, "remember": row["remember"]}


async def session_state(db, token: str) -> dict:
    if not configured():
        return {"configured": False, "valid": False, "email_code": get_settings().admin_email_code}
    valid = bool(token) and await db[ADMIN_SESSIONS].find_one(_live("session", token)) is not None
    return {"configured": True, "valid": valid, "email_code": get_settings().admin_email_code}


async def sign_out(db, token: str) -> None:
    if token:
        await db[ADMIN_SESSIONS].delete_one({"_id": _hash(token)})
