"""Automatic SEO upkeep, run by the scheduler every SEO_REFRESH_MINUTES (default 30):
1. rebuild the trend keyword list (`trend_keywords`) from the trending topics the collector has stored,
2. drop headlines nobody needs any more (optional retention),
3. tell the website to refresh its sitemap and keyword-driven pages (POST to WEB_REVALIDATE_URL).
Keywords here are trending search terms with the traffic bucket Google Trends reports. They are NOT Google Ads search volumes."""
import logging
import re
from collections import Counter
from datetime import timedelta
from typing import Any, Dict, Optional

import httpx

from app.core.config import get_settings
from app.core.database import HEADLINES, SCHEDULER_STATE, TOPICS, TREND_KEYWORDS, aware, utcnow
from app.core.redis import acquire_lock, release_lock

log = logging.getLogger(__name__)
JOB = "seo_refresh"


def slugify(text: str) -> str:
    return re.sub(r"[^\w]+", "-", text.lower(), flags=re.UNICODE).strip("-_")[:80]


async def refresh_keywords(db, now=None) -> Dict[str, int]:
    s, now = get_settings(), (now or utcnow())
    active_since = now - timedelta(hours=s.keyword_active_hours)
    topics = await db[TOPICS].find({"last_seen": {"$gte": now - timedelta(days=7)}}).limit(20000).to_list(length=20000)
    groups: Dict[str, list] = {}
    for t in topics:
        groups.setdefault(t["normalized_keyword"], []).append(t)
    was_active = {d["_id"] async for d in db[TREND_KEYWORDS].find({"active": True}, {"_id": 1})}
    upserts = 0
    expired = 0
    for norm, rows in groups.items():
        best = max(rows, key=lambda r: r.get("approx_traffic") or 0)
        last_seen = max(aware(r["last_seen"]) for r in rows)
        urls = {n.get("url") for r in rows for n in r.get("news", []) if n.get("url")}
        traffic = max((r.get("approx_traffic") or 0) for r in rows)
        doc = {"keyword": best["keyword"], "slug": slugify(best["keyword"]) or slugify(norm), "countries": sorted({r["country"] for r in rows}),
               "max_traffic": traffic, "traffic_label": best.get("approx_traffic_label"), "topic_ids": [r["_id"] for r in rows][:30],
               "headline_count": len(urls), "category": (Counter(r.get("category") for r in rows if r.get("category")).most_common(1) or [(None, 0)])[0][0],
               "first_seen": min(aware(r["first_seen"]) for r in rows), "last_seen": last_seen, "active": last_seen >= active_since,
               "rank_score": traffic * len({r["country"] for r in rows}), "updated_at": now}
        expired += 1 if norm in was_active and not doc["active"] else 0
        await db[TREND_KEYWORDS].update_one({"_id": norm}, {"$set": doc, "$setOnInsert": {"created_at": now}}, upsert=True)
        upserts += 1
    stale = await db[TREND_KEYWORDS].update_many({"active": True, "last_seen": {"$lt": active_since}}, {"$set": {"active": False}})
    return {"keywords": upserts, "deactivated": expired + stale.modified_count}


async def prune(db, now=None) -> int:
    days = get_settings().headline_keep_days
    if days <= 0:
        return 0
    res = await db[HEADLINES].delete_many({"last_seen": {"$lt": (now or utcnow()) - timedelta(days=days)}})
    return res.deleted_count


async def notify_web(client: Optional[httpx.AsyncClient] = None) -> Dict[str, Any]:
    """Ask the website to rebuild its sitemap and trending pages. Never raises: a failed call is retried next run."""
    s = get_settings()
    if not s.web_revalidate_url or not s.web_revalidate_secret:
        return {"status": "skipped", "reason": "WEB_REVALIDATE_URL / WEB_REVALIDATE_SECRET not set"}
    try:
        async with (client or httpx.AsyncClient(timeout=15.0)) as c:
            r = await c.post(s.web_revalidate_url, headers={"x-revalidate-secret": s.web_revalidate_secret})
        return {"status": "ok" if r.is_success else "error", "http": r.status_code}
    except httpx.HTTPError as e:
        return {"status": "error", "error": type(e).__name__}


async def run_seo_refresh(db, force: bool = False) -> Optional[Dict[str, Any]]:
    """Runs the job if it is due (or forced). Returns the result, or None when it was not due / another worker has it."""
    s, now = get_settings(), utcnow()
    state = await db[SCHEDULER_STATE].find_one({"_id": JOB}) or {}
    last = aware(state.get("last_run_at"))
    if not force and last is not None and now - last < timedelta(minutes=s.seo_refresh_minutes):
        return None
    token = await acquire_lock(JOB, ttl_seconds=600)
    if token is None:
        return None
    try:
        result: Dict[str, Any] = {"keywords": await refresh_keywords(db, now), "headlines_pruned": await prune(db, now)}
        result["website"] = await notify_web()
        await db[SCHEDULER_STATE].update_one({"_id": JOB}, {"$set": {"last_run_at": now, "result": result, "error": None}}, upsert=True)
        return result
    except Exception as e:  # noqa: BLE001 - never stop the scheduler loop
        log.exception("seo refresh failed")
        await db[SCHEDULER_STATE].update_one({"_id": JOB}, {"$set": {"last_run_at": now, "error": f"{type(e).__name__}: {e}"[:300]}}, upsert=True)
        return None
    finally:
        await release_lock(JOB, token)
