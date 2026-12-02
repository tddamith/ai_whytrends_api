"""Fetch (SSRF-safe: fixed host, validated country code), cache and persist Trending Now."""
import asyncio
import re
import time
from typing import Any, Dict, Optional, Tuple

import httpx
from fastapi import HTTPException

from app.core.database import utcnow
from app.modules.trending.parser import parse_feed

FEED_URL = "https://trends.google.com/trending/rss"
GEO_RE = re.compile(r"^[A-Z]{2}(-[A-Z0-9]{1,3})?$")  # US, LK, US-CA
CACHE_TTL = 600
MAX_BYTES = 2 * 1024 * 1024
COLLECTION = "trending_now"

_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_locks: Dict[str, asyncio.Lock] = {}
_transport: Optional[httpx.AsyncBaseTransport] = None  # tests inject a mock


def feed_url(geo: str) -> str:
    return f"{FEED_URL}?geo={geo}"


def normalize_geo(geo: str) -> str:
    g = geo.strip().upper()
    if not GEO_RE.match(g):
        raise HTTPException(422, "geo must be an ISO country code like US, LK or GB")
    return g


async def _download(geo: str) -> bytes:
    try:
        async with httpx.AsyncClient(timeout=10, transport=_transport, follow_redirects=False,
                                     headers={"User-Agent": "Mozilla/5.0 (compatible; WhyTrendsBot)"}) as c:
            async with c.stream("GET", FEED_URL, params={"geo": geo}) as r:
                if r.status_code in (400, 404):
                    raise HTTPException(404, f"No trending feed for '{geo}'")
                if r.status_code != 200:
                    raise HTTPException(502, "Upstream feed unavailable")
                buf = bytearray()
                async for chunk in r.aiter_bytes():
                    buf += chunk
                    if len(buf) > MAX_BYTES:
                        raise HTTPException(502, "Upstream feed too large")
                return bytes(buf)
    except httpx.HTTPError:
        raise HTTPException(502, "Upstream feed unavailable")


async def get_trending(geo: str, db, refresh: bool = False) -> Dict[str, Any]:
    geo = normalize_geo(geo)
    hit = _cache.get(geo)
    if hit and not refresh and time.monotonic() - hit[0] < CACHE_TTL:
        return hit[1]
    async with _locks.setdefault(geo, asyncio.Lock()):  # one upstream call per country at a time
        hit = _cache.get(geo)
        if hit and not refresh and time.monotonic() - hit[0] < CACHE_TTL:
            return hit[1]
        items = parse_feed(await _download(geo), geo)
        fetched = utcnow()
        for i in items:  # persist so the data also shows up via the AI query gateway
            await db[COLLECTION].update_one(
                {"geo": geo, "title": i["title"], "published_at": i["published_at"]},
                {"$set": {**i, "fetched_at": fetched}}, upsert=True)
        payload = {"geo": geo, "feed_url": feed_url(geo), "fetched_at": fetched.isoformat(),
                   "count": len(items),
                   "items": [{**i, "published_at": i["published_at"].isoformat() if i["published_at"] else None}
                             for i in items]}
        _cache[geo] = (time.monotonic(), payload)
        return payload
