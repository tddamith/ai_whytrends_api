import math
import re
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query

from app.core.config import get_settings
from app.core.database import NEWS_ARTICLES, TOPICS, get_db
from app.modules.auth.dependencies import rate_limited_scope
from app.modules.auth.schemas import Principal
from app.modules.news import discovery
from app.modules.news.safe_fetch import FetchError
from app.modules.news.schemas import DiscoverRequest, ExtractRequest
from app.modules.news.service import acquire, persist, public
from app.modules.news.extract import excerpt

router = APIRouter(prefix="/api/v1/news", tags=["news"])
read, discover_scope, extract_scope = rate_limited_scope("news:read"), rate_limited_scope("news:discover"), rate_limited_scope("news:extract")
AID = Path(..., pattern=r"^[a-f0-9]{24}$")
STATUSES = "^(ok|blocked_robots|paywalled|access_denied|not_found|blocked_ssrf|invalid_url|failed)$"


async def load_trend(db, trend_id: str) -> Dict[str, Any]:
    t = await db[TOPICS].find_one({"_id": trend_id})
    if not t:
        raise HTTPException(404, "Trend not found")
    return t


@router.post("/discover")
async def discover(body: DiscoverRequest, who: Principal = Depends(discover_scope), db=Depends(get_db)):
    """Fetch + extract the trend's news links, discover more reporting via GDELT, group related articles and flag duplicates."""
    if body.trend_id:
        t = await load_trend(db, body.trend_id)
        topic, geo, seeds = t["keyword"], t["country"], t.get("news", [])
    else:
        topic, geo, seeds = body.title or "", (body.geo or "").upper(), [n.model_dump() for n in body.news]
    g = await discovery.gather(topic, seeds, body.use_gdelt)
    for a in g.articles:
        await persist(db, a, body.trend_id)
    items = []
    for a in g.articles:
        i = g.info[a.id]
        items.append({**public(a.rec), "in_story": i["in_story"], "similarity": i["similarity"], "syndication_of": i["syndication_of"], "duplicate_kind": i["duplicate_kind"]})
    return {"topic": topic, "geo": geo, "trend_id": body.trend_id, "gdelt_status": g.gdelt_status,
            "counts": {"articles": len(items), "readable": sum(1 for a in g.articles if a.rec["fetch_status"] == "ok"),
                       "in_story": sum(1 for i in items if i["in_story"]), "duplicates": sum(1 for i in items if i["syndication_of"])},
            "articles": items, "steps": g.steps}


@router.post("/extract")
async def extract_preview(body: ExtractRequest, who: Principal = Depends(extract_scope)):
    """Extraction preview for one URL (not stored). Same SSRF + robots.txt + paywall rules as research."""
    art = await acquire(body.url, via="manual")
    r = art.rec
    if r["fetch_status"] in ("blocked_ssrf", "invalid_url"):
        raise HTTPException(422, f"URL not allowed: {r['fetch_error']}")
    limit = get_settings().preview_chars
    text = art.text
    preview = excerpt(text, limit) if text else None
    return {**{k: public(r)[k] for k in ("url", "final_url", "canonical_url", "domain", "publisher", "title", "description", "authors", "published_at",
                                          "language", "word_count", "fetch_status", "fetch_error", "paywalled", "paywall_reason", "ai_restricted",
                                          "injection_suspected", "wire_attribution", "extraction_method", "reliability")},
            "preview": preview, "preview_truncated": bool(text) and len(text) > limit,
            "note": "Preview only; the full text is not stored. Paywalled and robots-blocked pages are not retrieved."}


@router.get("")
async def list_news(trend_id: Optional[str] = Query(None, pattern=r"^[a-f0-9]{24}$"), domain: Optional[str] = Query(None, pattern=r"^[a-z0-9.\-]{1,100}$"),
                    status: Optional[str] = Query(None, pattern=STATUSES), q: Optional[str] = Query(None, max_length=100),
                    page: int = Query(1, ge=1, le=10000), page_size: int = Query(20, ge=1, le=100),
                    _: Principal = Depends(read), db=Depends(get_db)):
    query: Dict[str, Any] = {}
    if trend_id:
        query["trend_ids"] = trend_id
    if domain:
        query["registrable_domain"] = domain
    if status:
        query["fetch_status"] = status
    if q:
        query["title"] = {"$regex": re.escape(q), "$options": "i"}
    total = await db[NEWS_ARTICLES].count_documents(query)
    cur = db[NEWS_ARTICLES].find(query).sort([("published_at", -1), ("_id", 1)]).skip((page - 1) * page_size).limit(page_size)
    return {"items": [public(d) for d in await cur.to_list(length=page_size)], "total": total, "page": page, "page_size": page_size,
            "pages": max(1, math.ceil(total / page_size))}


@router.get("/{aid}")
async def get_news(aid: str = AID, _: Principal = Depends(read), db=Depends(get_db)):
    d = await db[NEWS_ARTICLES].find_one({"_id": aid})
    if not d:
        raise HTTPException(404, "Article not found")
    return public(d)
