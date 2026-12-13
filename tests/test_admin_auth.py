import time

import pytest

from app.core.config import get_settings
from app.core.database import ADMIN_SESSIONS, API_KEYS
from app.modules.admin_auth import service
from app.modules.auth.service import hash_key

KEY = {"X-API-Key": "wt_admin"}
URL = "/api/v1/admin-auth"
SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"   # RFC 6238 test secret
OWNER = "owner@example.com"


def test_totp_matches_rfc6238():
    assert service.totp(SECRET, 59 // 30) == "287082"


@pytest.fixture
async def auth(tclient, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "admin_email", OWNER)
    monkeypatch.setattr(s, "admin_totp_secret", SECRET)
    monkeypatch.setattr(s, "auth_secret", "x" * 32)
    monkeypatch.setattr(s, "auth_log_codes", True)
    await tclient.db[API_KEYS].insert_one({"name": "web", "key_hash": hash_key("wt_admin"), "scopes": ["admin:auth"]})
    await tclient.db[API_KEYS].insert_one({"name": "other", "key_hash": hash_key("wt_other"), "scopes": ["trends:read"]})
    sent = []

    async def fake_send(to, code):
        sent.append((to, code))
        return True

    monkeypatch.setattr(service, "send_sign_in_code", fake_send)

    async def post(path, **body):
        r = await tclient.post(f"{URL}/{path}", json=body, headers=KEY)
        return None if r.status_code == 204 else r.json()

    post.sent, post.client = sent, tclient
    return post


async def _pending(auth, **kw):
    challenge = (await auth("email-code", email=OWNER, **kw))["challenge"]
    return (await auth("verify-code", token=challenge, code=auth.sent[-1][1]))["pending"]


def _now_code():
    return service.totp(SECRET, int(time.time() // 30))


async def test_needs_key_with_scope(auth):
    assert (await auth.client.post(f"{URL}/session", json={})).status_code == 401
    assert (await auth.client.post(f"{URL}/session", json={}, headers={"X-API-Key": "wt_other"})).status_code == 403


async def test_full_sign_in_and_out(auth):
    pending = await _pending(auth, remember=True)
    assert (await auth("session", token=pending)) == {"configured": True, "valid": False}   # 2nd step still needed
    done = await auth("verify-totp", token=pending, code=_now_code())
    assert done["status"] == "ok" and done["remember"] and done["max_age"] == service.LONG_SESSION_SECONDS
    assert (await auth("session", token=done["session"]))["valid"]
    assert not await auth.client.db[ADMIN_SESSIONS].find_one({"_id": done["session"]})       # only the hash is stored
    await auth("sign-out", token=done["session"])
    assert not (await auth("session", token=done["session"]))["valid"]


async def test_codes_work_once(auth):
    challenge = (await auth("email-code", email=OWNER))["challenge"]
    code = auth.sent[-1][1]
    assert (await auth("verify-code", token=challenge, code=code))["status"] == "ok"
    assert (await auth("verify-code", token=challenge, code=code))["status"] == "expired"
    totp = _now_code()
    assert (await auth("verify-totp", token=await _pending(auth), code=totp))["status"] == "ok"
    assert (await auth("verify-totp", token=await _pending(auth), code=totp))["status"] == "wrong"


async def test_resend_replaces_the_old_code(auth):
    first = (await auth("email-code", email=OWNER))["challenge"]
    code = auth.sent[-1][1]
    await auth("email-code", email=OWNER, previous=first)
    assert (await auth("verify-code", token=first, code=code))["status"] == "expired"


async def test_unknown_email_looks_the_same_and_gets_no_mail(auth):
    out = await auth("email-code", email="someone@else.com")
    assert out["status"] == "sent" and out["challenge"] and not auth.sent
    wrong = await auth("verify-code", token=out["challenge"], code="000000")
    assert wrong["status"] == "wrong" and wrong["tries_left"] == 4


async def test_wrong_tries_lock(auth):
    challenge = (await auth("email-code", email=OWNER))["challenge"]
    wrong = "000000" if auth.sent[-1][1] != "000000" else "111111"
    states = [(await auth("verify-code", token=challenge, code=wrong, ip="1.1.1.1"))["status"] for _ in range(6)]
    assert states == ["wrong"] * 4 + ["locked", "locked"]
    # a fresh code does not lift the block for that address
    again = (await auth("email-code", email=OWNER, ip="1.1.1.1"))["challenge"]
    assert (await auth("verify-code", token=again, code=auth.sent[-1][1], ip="1.1.1.1"))["status"] == "locked"


async def test_code_email_limit(auth):
    states = [(await auth("email-code", email=OWNER))["status"] for _ in range(6)]
    assert states == ["sent"] * 5 + ["locked"]


async def test_changing_the_authenticator_ends_sessions(auth, monkeypatch):
    done = await auth("verify-totp", token=await _pending(auth), code=_now_code())
    monkeypatch.setattr(get_settings(), "admin_totp_secret", "A" * 32)
    assert not (await auth("session", token=done["session"]))["valid"]


async def test_not_configured(auth, monkeypatch):
    monkeypatch.setattr(get_settings(), "auth_secret", "")
    assert (await auth("email-code", email=OWNER))["status"] == "not_configured"
    assert (await auth("session", token="x")) == {"configured": False, "valid": False}
