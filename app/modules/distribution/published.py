"""Social distribution · Published posts: every send a platform confirmed (status "published"), newest first, with the story it
carried and a link to the live post. Same access rule as the queue: a key with `distribution:queue` plus the admin's session in
`X-Admin-Session`. Read-only. Reach, engagement and clicks are not collected (no platform insights yet), so they are not returned."""
from datetime import datetime, timedelta
from typing import Any, Dict, Literal, Optional

from fastapi import APIRouter, Depends, Query

from app.core.database import DIST_QUEUE, DIST_SENDS, aware, get_db
from app.modules.auth.dependencies import require_scope
from app.modules.distribution import queue
from app.modules.distribution.providers import PROVIDERS
from app.modules.distribution.router import admin_session

router = APIRouter(prefix="/api/v1/distribution", tags=["distribution"],
                   dependencies=[Depends(require_scope("distribution:queue")), Depends(admin_session)])
Platform = Literal["facebook", "instagram", "x", "linkedin", "pinterest", "reddit"]
MAX_PAGE = 500


async def published_view(db, days: int = 7, platform: Optional[str] = None, page: int = 1, page_size: int = 50,
                         now: Optional[datetime] = None) -> Dict[str, Any]:
    now = now or queue.utcnow()
    since = now - timedelta(days=days)
    q: Dict[str, Any] = {"status": "published", "finished_at": {"$gte": since}}
    if platform:
        q["platform"] = platform
    total = await db[DIST_SENDS].count_documents(q)
    sends = await db[DIST_SENDS].find(q).sort("finished_at", -1).skip((page - 1) * page_size).limit(page_size).to_list(length=page_size)
    items = {i["_id"]: i for i in await db[DIST_QUEUE].find({"_id": {"$in": list({s["item_id"] for s in sends})}},
                                                            {"article": 1, "keyword": 1, "country": 1, "source": 1}).to_list(length=page_size)} if sends else {}
    rows = []
    for s in sends:
        it = items.get(s["item_id"]) or {}
        art = it.get("article") or {}
        rows.append({"id": s["_id"], "item_id": s["item_id"], "platform": s["platform"], "account_id": s["account_id"], "account_name": s["account_name"],
                     "published_at": aware(s.get("finished_at")), "scheduled_at": aware(s.get("at")), "post_url": s.get("post_url"),
                     "source": it.get("source") or s.get("source") or "autopilot", "keyword": it.get("keyword"),
                     "country": it.get("country"), "country_name": queue.country_name(it["country"]) if it.get("country") else None,
                     "article": {"id": art.get("id"), "slug": art.get("slug"), "headline": art.get("headline"), "image_url": art.get("image_url")}})

    # numbers for the whole period (all platforms unless one is picked)
    period: Dict[str, Any] = {"finished_at": {"$gte": since}, **({"platform": platform} if platform else {})}
    failed = await db[DIST_SENDS].count_documents({**period, "status": {"$in": ["failed", "missed"]}})
    item_ids = await db[DIST_SENDS].distinct("item_id", {**period, "status": "published"})
    articles = await db[DIST_QUEUE].distinct("article.id", {"_id": {"$in": item_ids}}) if item_ids else []
    per_platform = {p: await db[DIST_SENDS].count_documents({**period, "status": "published", "platform": p}) for p in PROVIDERS}
    return {
        "period": {"days": days, "since": since, "until": now, "platform": platform},
        "kpis": {"published": total, "failed": failed, "success_rate": round(total * 100 / (total + failed), 1) if total + failed else None,
                 "articles": len(articles), "accounts": len(await db[DIST_SENDS].distinct("account_id", {**period, "status": "published"})),
                 "by_platform": {p: n for p, n in per_platform.items() if n}},
        "rows": rows, "page": page, "page_size": page_size, "total": total, "pages": max(1, -(-total // page_size)),
    }


@router.get("/published")
async def published(days: int = Query(7, ge=1, le=90), platform: Optional[Platform] = None,
                    page: int = Query(1, ge=1, le=1000), page_size: int = Query(50, ge=1, le=MAX_PAGE), db=Depends(get_db)):
    return await published_view(db, days, platform, page, page_size)
