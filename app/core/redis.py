"""Redis client + fail-open JSON cache + distributed lock.
If Redis is down the API still works (uncached) and collections still run (unlocked, with a warning)."""
import hashlib
import json
import logging
from typing import Any, Awaitable, Callable, Optional

import redis.asyncio as aioredis

from app.core.config import build_redis_url, get_settings

log = logging.getLogger(__name__)
_client: Optional[aioredis.Redis] = None
_override = None  # tests inject fakeredis


def get_redis():
    global _client
    if _override is not None:
        return _override
    if _client is None:
        _client = aioredis.from_url(build_redis_url(get_settings()), decode_responses=True,
                                    socket_connect_timeout=2, socket_timeout=2)
    return _client


async def close_redis() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


VERSION_KEY = "trends:cache_version"


async def _version(r) -> str:
    return (await r.get(VERSION_KEY)) or "0"


async def cached_json(name: str, params: dict, loader: Callable[[], Awaitable[Any]], ttl: Optional[int] = None) -> Any:
    """Return cached JSON or call loader(). Keys embed a version that is bumped after every collection."""
    ttl = ttl if ttl is not None else get_settings().cache_ttl_seconds
    try:
        r = get_redis()
        digest = hashlib.sha1(json.dumps(params, sort_keys=True, default=str).encode()).hexdigest()[:16]
        key = f"trends:{await _version(r)}:{name}:{digest}"
        hit = await r.get(key)
        if hit is not None:
            return json.loads(hit)
    except Exception as e:  # noqa: BLE001 - cache must never break the request
        log.warning("redis cache read failed: %s", e)
        return await loader()
    data = await loader()
    try:
        await r.set(key, json.dumps(data, default=str), ex=ttl)
    except Exception as e:  # noqa: BLE001
        log.warning("redis cache write failed: %s", e)
    return data


async def invalidate_trend_cache() -> None:
    try:
        await get_redis().incr(VERSION_KEY)
    except Exception as e:  # noqa: BLE001
        log.warning("redis invalidate failed: %s", e)


async def acquire_lock(name: str, ttl_seconds: int) -> Optional[str]:
    """Returns a token if acquired, '' if Redis is unavailable (fail-open), None if someone else holds it."""
    import secrets
    token = secrets.token_hex(8)
    try:
        ok = await get_redis().set(f"lock:{name}", token, nx=True, ex=ttl_seconds)
        return token if ok else None
    except Exception as e:  # noqa: BLE001
        log.warning("redis lock unavailable, proceeding unlocked: %s", e)
        return ""


async def release_lock(name: str, token: Optional[str]) -> None:
    if not token:
        return
    try:
        r = get_redis()
        if await r.get(f"lock:{name}") == token:  # only release our own lock
            await r.delete(f"lock:{name}")
    except Exception as e:  # noqa: BLE001
        log.warning("redis unlock failed: %s", e)
