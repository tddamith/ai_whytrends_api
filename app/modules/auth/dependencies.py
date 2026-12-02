from datetime import datetime, timezone

from fastapi import Depends, Header, HTTPException, status

from app.core.database import API_KEYS, get_db
from app.core.rate_limit import limiter
from app.modules.auth.schemas import Principal
from app.modules.auth.service import hash_key


async def authenticate(x_api_key: str = Header(default=""), db=Depends(get_db)) -> Principal:
    unauthorized = HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or missing API key")
    if not x_api_key or len(x_api_key) > 200:
        raise unauthorized
    row = await db[API_KEYS].find_one({"key_hash": hash_key(x_api_key)})
    if row is None or row.get("revoked"):
        raise unauthorized
    exp = row.get("expires_at")
    if exp:
        exp = exp if exp.tzinfo else exp.replace(tzinfo=timezone.utc)
        if exp < datetime.now(timezone.utc):
            raise unauthorized
    return Principal(str(row["_id"]), row["name"], frozenset(row.get("scopes", [])))


def require_scope(scope: str):
    async def dep(p: Principal = Depends(authenticate)) -> Principal:
        if scope not in p.scopes:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Missing scope")
        return p
    return dep


async def rate_limited(p: Principal = Depends(authenticate)) -> Principal:
    limiter.check(p.key_id)
    return p


def rate_limited_scope(scope: str):
    async def dep(p: Principal = Depends(require_scope(scope))) -> Principal:
        limiter.check(p.key_id)
        return p
    return dep
