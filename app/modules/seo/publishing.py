"""Publishing. Public readers only ever see `live` (an immutable snapshot taken at publish time), never the working copy:
drafts, in-review edits, rejected content and unpublished articles cannot leak."""
import copy
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

import httpx
from fastapi import HTTPException

from app.core.config import get_settings
from app.core.database import RESEARCH_REPORTS, SEO_ARTICLES, aware, utcnow
from app.core.redis import invalidate_trend_cache

log = logging.getLogger(__name__)
_transport: Optional[httpx.AsyncBaseTransport] = None   # tests inject a mock


def check_publishable(art: Dict[str, Any]) -> None:
    if art["status"] != "approved":
        raise HTTPException(409, f"Only approved articles can be published (this one is {art['status']}).")
    q = art.get("quality")
    if not q or q.get("revision") != art["revision"] or not q.get("passed"):
        raise HTTPException(409, "The current revision has no passing quality check. Run it again before publishing.")


async def notify_web(slugs: list) -> None:
    """Ask the Next.js site to refresh its ISR cache. Best effort: the site also revalidates on a timer."""
    s = get_settings()
    if not s.web_revalidate_url:
        return
    try:
        async with httpx.AsyncClient(timeout=3.0, trust_env=False, transport=_transport) as c:
            await c.post(s.web_revalidate_url, headers={"x-revalidate-secret": s.web_revalidate_secret}, json={"slugs": slugs})
    except Exception as e:  # noqa: BLE001
        log.warning("web revalidation failed: %s", type(e).__name__)


def _snapshot(art: Dict[str, Any], now: datetime, breaking: bool, trend_country: Optional[str] = None) -> Dict[str, Any]:
    prev = art.get("live")
    c = copy.deepcopy(art["content"])
    history = list((prev or {}).get("slug_history", []))
    if prev and prev["slug"] != c["slug"] and prev["slug"] not in history:
        history.append(prev["slug"])
    first = (art["publication"].get("first_published_at")) or now
    return {"revision": art["revision"], "slug": c["slug"], "slug_history": history, "content": c, "author": art.get("author"), "geo": art["geo"], "language": art["language"],
            "published_at": first, "updated_at": now, "breaking": breaking, "trend_country": trend_country}


async def publish(db, art: Dict[str, Any], publish_at: Optional[datetime], breaking: bool) -> Dict[str, Any]:
    check_publishable(art)
    rep = await db[RESEARCH_REPORTS].find_one({"_id": art["research_id"]}, {"status": 1, "trend_country": 1})
    if not rep or rep["status"] != "completed":
        raise HTTPException(409, "The research report behind this article is no longer completed.")
    now = utcnow()
    if publish_at is not None:
        when = publish_at if publish_at.tzinfo else None
        if when is None:
            raise HTTPException(422, "publish_at must include a timezone (e.g. 2026-12-05T09:00:00Z).")
        if when <= now + timedelta(seconds=30):
            raise HTTPException(422, "publish_at must be in the future. Omit it to publish now.")
        await db[SEO_ARTICLES].update_one({"_id": art["_id"]}, {"$set": {"publication.state": "scheduled", "publication.scheduled_at": when, "publication.breaking": breaking,
                                                                          "publication.schedule_error": None, "updated_at": now}})
        return await db[SEO_ARTICLES].find_one({"_id": art["_id"]})
    live = _snapshot(art, now, breaking, rep.get("trend_country"))
    await db[SEO_ARTICLES].update_one({"_id": art["_id"]}, {"$set": {
        "live": live, "status": "published", "publication.state": "published", "publication.published_at": live["published_at"], "publication.first_published_at": live["published_at"],
        "publication.scheduled_at": None, "publication.unpublished_at": None, "publication.breaking": breaking, "publication.schedule_error": None, "updated_at": now}})
    await invalidate_trend_cache()
    await notify_web([live["slug"]] + live["slug_history"])
    from app.modules.social_posts.service import on_publish       # local import: it imports this module
    await on_publish(db, art["_id"])                              # queues only; the scheduler writes the post
    return await db[SEO_ARTICLES].find_one({"_id": art["_id"]})


async def unpublish(db, art: Dict[str, Any]) -> Dict[str, Any]:
    if art["publication"]["state"] not in ("published", "scheduled"):
        raise HTTPException(409, "This article is not published or scheduled.")
    slugs = ([art["live"]["slug"]] + art["live"]["slug_history"]) if art.get("live") else []
    now = utcnow()
    upd: Dict[str, Any] = {"publication.state": "unpublished", "publication.unpublished_at": now, "publication.scheduled_at": None, "updated_at": now}
    if art["status"] == "published":
        upd["status"] = "approved"                       # still approved: it can be published again
    await db[SEO_ARTICLES].update_one({"_id": art["_id"]}, {"$set": upd})
    await invalidate_trend_cache()
    await notify_web(slugs)
    return await db[SEO_ARTICLES].find_one({"_id": art["_id"]})


async def publish_due(db) -> int:
    """Promote scheduled articles whose time has come. Re-validates at publish time: edited or no-longer-approved articles are NOT published."""
    n = 0
    now = utcnow()
    for art in await db[SEO_ARTICLES].find({"publication.state": "scheduled"}).to_list(length=200):
        when = aware(art["publication"].get("scheduled_at"))
        if when is None or when > now:
            continue
        try:
            await publish(db, {**art, "publication": {**art["publication"], "state": "unpublished"}}, None, bool(art["publication"].get("breaking")))
            n += 1
        except HTTPException as e:
            await db[SEO_ARTICLES].update_one({"_id": art["_id"]}, {"$set": {"publication.state": "unpublished", "publication.scheduled_at": None,
                                                                              "publication.schedule_error": f"Scheduled publish skipped: {e.detail}", "updated_at": now}})
    return n
