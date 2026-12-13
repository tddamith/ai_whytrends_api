"""Social distribution · Connected accounts: list, connect (OAuth), sync, reconnect, rename workspace, disconnect.
Tokens never leave the API: responses carry only names, status and dates."""
import hashlib
import secrets
from datetime import datetime, timedelta
from typing import Optional

from pymongo import ReturnDocument

from app.core.config import get_settings
from app.core.database import DIST_ACCOUNTS, DIST_OAUTH, aware, utcnow
from app.modules.distribution import crypto
from app.modules.distribution.providers import PROVIDERS, Found, Grant, PlatformError, Revoked, pkce_challenge

STATE_SECONDS = 10 * 60
REFRESH_AHEAD = timedelta(hours=1)     # refresh an access token this long before it runs out


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def ready() -> Optional[str]:
    """None when the shared settings are in place, else what is missing."""
    s = get_settings()
    if not s.distribution_redirect_url:
        return "DISTRIBUTION_REDIRECT_URL is not set"
    if len(s.distribution_token_key) < 32:
        return "DISTRIBUTION_TOKEN_KEY must be at least 32 characters"
    return None


def platform_list() -> list:
    base = ready() is None
    return [{"platform": p.platform, "name": p.name, "kind": p.kind, "configured": base and p.configured()} for p in PROVIDERS.values()]


def _access_until(row: dict) -> Optional[datetime]:
    """When posting stops working unless someone reconnects. None = no known end."""
    if row.get("refresh_token"):
        return aware(row.get("refresh_expires_at"))
    return aware(row.get("expires_at"))


def view(row: dict) -> dict:
    now = utcnow()
    until = _access_until(row)
    days = None if until is None else max(0, (until - now).days)
    if row.get("revoked") or (until is not None and until <= now):
        status = "reconnect_needed"
    elif until is not None and until - now <= timedelta(days=get_settings().distribution_expiry_warn_days):
        status = "expiring"
    else:
        status = "connected"
    return {"id": row["_id"], "platform": row["platform"], "name": row["name"], "kind": row["kind"], "workspace": row.get("workspace", ""),
            "status": status, "access_until": until, "expires_in_days": days if status == "expiring" else None,
            "last_sync_at": aware(row.get("last_sync_at")), "connected_at": aware(row.get("connected_at")), "last_error": row.get("last_error")}


async def list_accounts(db) -> dict:
    rows = await db[DIST_ACCOUNTS].find({}).sort([("platform", 1), ("name", 1)]).to_list(length=500)
    items = [view(r) for r in rows]
    return {"accounts": items, "platforms": platform_list(), "summary": {
        "total": len(items),
        "connected": sum(i["status"] != "reconnect_needed" for i in items),
        "expiring": sum(i["status"] == "expiring" for i in items),
        "reconnect_needed": sum(i["status"] == "reconnect_needed" for i in items),
        "platforms_connected": len({i["platform"] for i in items if i["status"] != "reconnect_needed"}),
        "platforms_total": len(PROVIDERS),
    }}


async def start_connect(db, platform: str, workspace: str, session: str, account_id: Optional[str] = None) -> dict:
    provider = PROVIDERS.get(platform)
    if provider is None:
        return {"status": "unknown_platform"}
    if ready() or not provider.configured():
        return {"status": "not_configured", "detail": ready() or f"{provider.name} app credentials are not set"}
    if provider.setup_problem():
        return {"status": "not_configured", "detail": provider.setup_problem()}
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
    await db[DIST_OAUTH].insert_one({"_id": _hash(state), "platform": platform, "workspace": workspace.strip(), "account_id": account_id,
                                     "session": _hash(session), "verifier": crypto.seal(verifier),
                                     "expires_at": utcnow() + timedelta(seconds=STATE_SECONDS)})
    return {"status": "ok", "platform": platform, "authorize_url": provider.authorize_url(state, pkce_challenge(verifier))}


async def reconnect(db, account_id: str, session: str) -> Optional[dict]:
    row = await db[DIST_ACCOUNTS].find_one({"_id": account_id})
    if row is None:
        return None
    return await start_connect(db, row["platform"], row.get("workspace", ""), session, account_id)


def _token_fields(g: Grant) -> dict:
    return {"access_token": crypto.seal(g.access_token), "refresh_token": crypto.seal(g.refresh_token),
            "expires_at": g.expires_at, "refresh_expires_at": g.refresh_expires_at}


async def _save(db, platform: str, f: Found, workspace: str) -> dict:
    now = utcnow()
    return await db[DIST_ACCOUNTS].find_one_and_update(
        {"platform": platform, "external_id": f.external_id},
        {"$set": {"name": f.name, "kind": f.kind, "extra": f.extra, "revoked": False, "last_error": None, "last_sync_at": now, **_token_fields(f.grant)},
         "$setOnInsert": {"_id": secrets.token_hex(8), "workspace": workspace or "Worldwide", "connected_at": now}},
        upsert=True, return_document=ReturnDocument.AFTER)


async def finish_connect(db, state: str, code: str, error: str, session: str) -> dict:
    """The website's callback page forwards ?state=&code= (or ?error=) here. The state works once, for 10 minutes, in the same admin session."""
    pending = await db[DIST_OAUTH].find_one_and_delete({"_id": _hash(state or "-"), "session": _hash(session), "expires_at": {"$gt": utcnow()}})
    if pending is None:
        return {"status": "expired"}
    if error or not code:
        return {"status": "denied", "detail": error[:200] or "no code returned"}
    provider = PROVIDERS[pending["platform"]]
    try:
        found = await provider.discover(await provider.exchange(code, crypto.unseal(pending["verifier"])))
    except PlatformError as e:
        return {"status": "platform_error", "detail": str(e)}
    if not found:
        return {"status": "no_accounts", "detail": f"This {provider.name} sign-in has no {provider.kind} you manage."}
    saved = [view(await _save(db, pending["platform"], f, pending["workspace"])) for f in found]
    wanted = pending.get("account_id")
    return {"status": "ok", "accounts": saved, "reconnected": None if wanted is None else any(a["id"] == wanted for a in saved)}


async def fresh_token(db, row: dict) -> str:
    """The account's access token, refreshed (and saved) first when it runs out within REFRESH_AHEAD.
    Raises Revoked / TokenKeyError when the account must be reconnected, PlatformError when the platform is unavailable."""
    token, refresh = crypto.unseal(row.get("access_token")), crypto.unseal(row.get("refresh_token"))
    expires = aware(row.get("expires_at"))
    if refresh and (expires is None or expires - utcnow() <= REFRESH_AHEAD):
        g = await PROVIDERS[row["platform"]].refresh(refresh)
        await db[DIST_ACCOUNTS].update_one({"_id": row["_id"]}, {"$set": _token_fields(g)})
        token = g.access_token
    return token


async def mark_revoked(db, account_id: str, error: str) -> None:
    await db[DIST_ACCOUNTS].update_one({"_id": account_id}, {"$set": {"revoked": True, "last_error": error[:300]}})


async def sync(db, account_id: str) -> Optional[dict]:
    """Refreshes the token if it is about to run out, then asks the platform whether it still accepts it (and for the current name)."""
    row = await db[DIST_ACCOUNTS].find_one({"_id": account_id})
    if row is None:
        return None
    provider = PROVIDERS[row["platform"]]
    update: dict = {}
    try:
        token = await fresh_token(db, row)
        update.update(name=await provider.check(token, row), revoked=False, last_error=None, last_sync_at=utcnow())
        result = "ok"
    except (Revoked, crypto.TokenKeyError) as e:
        update.update(revoked=True, last_error=str(e)[:300], last_sync_at=utcnow())
        result = "reconnect_needed"
    except PlatformError as e:   # platform down or rate limited: keep the account as it was, show the error
        update.update(last_error=str(e)[:300])
        result = "platform_error"
    row = await db[DIST_ACCOUNTS].find_one_and_update({"_id": account_id}, {"$set": update}, return_document=ReturnDocument.AFTER)
    return {"result": result, "account": view(row)}


async def set_workspace(db, account_id: str, workspace: str) -> Optional[dict]:
    row = await db[DIST_ACCOUNTS].find_one_and_update({"_id": account_id}, {"$set": {"workspace": workspace.strip()}},
                                                      return_document=ReturnDocument.AFTER)
    return None if row is None else view(row)


async def disconnect(db, account_id: str) -> Optional[dict]:
    """Revokes at the platform where it offers that (best effort), then deletes the account and its tokens."""
    row = await db[DIST_ACCOUNTS].find_one({"_id": account_id})
    if row is None:
        return None
    revoked = False
    try:
        revoked = await PROVIDERS[row["platform"]].revoke(crypto.unseal(row.get("access_token")), crypto.unseal(row.get("refresh_token")))
    except (PlatformError, crypto.TokenKeyError):
        pass
    await db[DIST_ACCOUNTS].delete_one({"_id": account_id})
    return {"deleted": True, "revoked_at_platform": revoked}
