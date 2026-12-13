"""Public read-only API consumed by the Next.js site. No API key, per-IP rate limit, GET only.
Everything is built from the published snapshot (`live`) through explicit whitelists: nothing else can leak."""
import re
import time
from collections import defaultdict, deque
from datetime import timedelta
from typing import Any, Deque, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response

from app.core.config import get_settings
from app.core.database import DIST_CREATIONS, HEADLINES, SEO_ARTICLES, TOPICS, TREND_KEYWORDS, aggregate, get_db, utcnow
from app.core.redis import cached_json
from app.modules.collector.countries import COUNTRIES
from app.modules.news.textsim import cosine, tfidf
from app.modules.trends import service as trends_service

router = APIRouter(prefix="/api/public/v1", tags=["public"])
PUBLISHED: Dict[str, Any] = {"publication.state": "published", "live": {"$ne": None}}
CACHE = "public, max-age=30, stale-while-revalidate=300"
_hits: Dict[str, Deque[float]] = defaultdict(deque)


async def ip_limit(request: Request) -> None:
    ip = request.client.host if request.client else "?"
    limit, now, q = get_settings().public_rate_limit_per_minute, time.monotonic(), _hits[ip]
    while q and now - q[0] > 60:
        q.popleft()
    if len(q) >= limit:
        raise HTTPException(429, "Rate limit exceeded", headers={"Retry-After": "60"})
    q.append(now)


def iso(v: Any) -> Any:
    return v.isoformat() if hasattr(v, "isoformat") else v


def card(d: Dict[str, Any]) -> Dict[str, Any]:
    l, c = d["live"], d["live"]["content"]
    return {"slug": l["slug"], "headline": c["headline"], "excerpt": c["excerpt"], "category": c["category"], "category_slug": c["category_slug"], "country": d["geo"], "language": d["language"],
            "published_at": iso(l["published_at"]), "updated_at": iso(l["updated_at"]), "tags": c["tags"], "featured_image": c.get("featured_image"), "reading_minutes": c.get("reading_minutes", 1),
            "breaking": bool(l.get("breaking"))}


def full(d: Dict[str, Any]) -> Dict[str, Any]:
    l, c = d["live"], d["live"]["content"]
    return {**card(d), "seo_title": c["seo_title"], "meta_description": c["meta_description"], "h1": c["h1"], "body_html": c["body_html"], "faqs": c.get("faqs", []),
            "word_count": c.get("word_count"), "primary_keyword": c.get("primary_keyword"), "secondary_keywords": c.get("secondary_keywords", []),
            "author": (l.get("author") or {}).get("name"), "search_intent": c.get("search_intent"), "reporting_notes": c.get("uncertainty_notes", []),
            "sources": [{"publisher": s.get("publisher"), "title": s.get("title"), "url": s["url"], "published_at": s.get("published_at")} for s in c.get("sources", [])],
            "internal_links": c.get("internal_links", [])}


def sort_pub(cur):
    return cur.sort([("live.published_at", -1), ("_id", 1)])


async def _cached(name: str, params: dict, loader, response: Response):
    response.headers["Cache-Control"] = CACHE
    return await cached_json(f"public_{name}", params, loader, ttl=60)


@router.get("/articles", dependencies=[Depends(ip_limit)])
async def articles(response: Response, category: Optional[str] = Query(None, pattern=r"^[a-z0-9-]{1,40}$"), country: Optional[str] = Query(None, pattern=r"^[A-Za-z]{2}$"),
                   tag: Optional[str] = Query(None, max_length=40), q: Optional[str] = Query(None, max_length=100), breaking: Optional[bool] = None,
                   page: int = Query(1, ge=1, le=500), page_size: int = Query(12, ge=1, le=50), db=Depends(get_db)):
    params = dict(category=category, country=country.upper() if country else None, tag=tag, q=q, breaking=breaking, page=page, page_size=page_size)

    async def load():
        f: Dict[str, Any] = dict(PUBLISHED)
        if category:
            f["live.content.category_slug"] = category
        if params["country"]:
            f["geo"] = params["country"]
        if tag:
            f["live.content.tags"] = tag.lower()
        if q:
            f["$or"] = [{"live.content.headline": {"$regex": re.escape(q), "$options": "i"}}, {"live.content.tags": q.lower()}, {"live.content.excerpt": {"$regex": re.escape(q), "$options": "i"}}]
        if breaking:
            f["live.breaking"] = True
            f["live.published_at"] = {"$gte": utcnow() - timedelta(hours=12)}
        total = await db[SEO_ARTICLES].count_documents(f)
        docs = await sort_pub(db[SEO_ARTICLES].find(f)).skip((page - 1) * page_size).limit(page_size).to_list(length=page_size)
        return {"items": [card(d) for d in docs], "total": total, "page": page, "page_size": page_size, "pages": max(1, -(-total // page_size))}
    return await _cached("articles", params, load, response)


@router.get("/articles/{slug}", dependencies=[Depends(ip_limit)])
async def article(response: Response, slug: str = Path(..., pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$", max_length=100), db=Depends(get_db)):
    async def load():
        d = await db[SEO_ARTICLES].find_one({**PUBLISHED, "live.slug": slug})
        if d:
            return full(d)
        old = await db[SEO_ARTICLES].find_one({**PUBLISHED, "live.slug_history": slug}, {"live.slug": 1})
        return {"redirect_to": old["live"]["slug"]} if old else None
    data = await _cached("article", {"slug": slug}, load, response)
    if data is None:
        raise HTTPException(404, "Article not found")
    return data


async def related_docs(db, me: Dict[str, Any], limit: int) -> List[Dict[str, Any]]:
    others = await sort_pub(db[SEO_ARTICLES].find({**PUBLISHED, "live.slug": {"$ne": me["live"]["slug"]}})).limit(200).to_list(length=200)

    def text(d):
        c = d["live"]["content"]
        return " ".join([c["headline"], c.get("primary_keyword") or "", " ".join(c["tags"]), c["excerpt"]])
    vecs = tfidf([text(me)] + [text(d) for d in others])
    scored = sorted(((cosine(vecs[0], v) + (0.1 if d["live"]["content"]["category"] == me["live"]["content"]["category"] else 0) + (0.05 if d["geo"] == me["geo"] else 0), d)
                     for d, v in zip(others, vecs[1:])), key=lambda x: -x[0])
    return [d for s, d in scored if s > 0.05][:limit] or others[:limit]


@router.get("/articles/{slug}/related", dependencies=[Depends(ip_limit)])
async def related(response: Response, slug: str = Path(..., pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$", max_length=100), limit: int = Query(4, ge=1, le=10), db=Depends(get_db)):
    async def load():
        me = await db[SEO_ARTICLES].find_one({**PUBLISHED, "live.slug": slug})
        return {"items": [card(d) for d in await related_docs(db, me, limit)]} if me else None
    data = await _cached("related", {"slug": slug, "limit": limit}, load, response)
    if data is None:
        raise HTTPException(404, "Article not found")
    return data


@router.get("/categories", dependencies=[Depends(ip_limit)])
async def categories(response: Response, db=Depends(get_db)):
    async def load():
        rows = await aggregate(db[SEO_ARTICLES], [{"$match": PUBLISHED}, {"$group": {"_id": {"slug": "$live.content.category_slug", "name": "$live.content.category"}, "count": {"$sum": 1}}}, {"$sort": {"count": -1}}])
        return {"items": [{"slug": r["_id"]["slug"], "name": r["_id"]["name"], "count": r["count"]} for r in rows]}
    return await _cached("categories", {}, load, response)


@router.get("/countries", dependencies=[Depends(ip_limit)])
async def countries(response: Response, db=Depends(get_db)):
    async def load():
        rows = await aggregate(db[SEO_ARTICLES], [{"$match": PUBLISHED}, {"$group": {"_id": "$geo", "count": {"$sum": 1}}}, {"$sort": {"count": -1}}])
        return {"items": [{"code": r["_id"], "name": (COUNTRIES.get(r["_id"]) or {}).get("name", r["_id"]), "count": r["count"]} for r in rows]}
    return await _cached("countries", {}, load, response)


@router.get("/trending", dependencies=[Depends(ip_limit)])
async def trending(response: Response, country: Optional[str] = Query(None, pattern=r"^[A-Za-z]{2}$"), limit: int = Query(10, ge=1, le=30), db=Depends(get_db)):
    """Trending topics. Per-country figures stay per country; the cross-country list is NOT an official global ranking."""
    cc = country.upper() if country else None

    async def load():
        if cc:
            cutoff = utcnow() - timedelta(hours=get_settings().active_window_hours)
            docs = await db[TOPICS].find({"country": cc, "last_seen": {"$gte": cutoff}}).sort([("approx_traffic", -1), ("last_seen", -1)]).limit(limit).to_list(length=limit)
            return {"country": cc, "country_name": (COUNTRIES.get(cc) or {}).get("name", cc), "scope": "country",
                    "items": [{"keyword": d["keyword"], "country": d["country"], "approx_traffic_label": d.get("approx_traffic_label"), "news_count": d.get("news_count", 0),
                               "first_seen": iso(d.get("first_seen")), "last_seen": iso(d.get("last_seen")), "category": d.get("category")} for d in docs],
                    "traffic_note": trends_service.TRAFFIC_NOTE}
        top = await trends_service.worldwide_top10(db)
        return {"country": None, "scope": "tracked_countries", "methodology": top["methodology"], "traffic_note": top["traffic_note"],
                "items": [{"keyword": i["keyword"], "country_count": i["country_count"], "related_news_count": i["related_news_count"],
                           "countries": [{"country": c["country"], "approx_traffic_label": c["approx_traffic_label"]} for c in i["countries"]]} for i in top["items"][:limit]]}
    return await _cached("trending", {"c": cc, "l": limit}, load, response)


@router.get("/trending/countries", dependencies=[Depends(ip_limit)])
async def trending_countries(response: Response, db=Depends(get_db)):
    async def load():
        rows = (await trends_service.countries(db))["items"]
        return {"items": [{"code": r["code"], "name": r["name"], "active_topics": r["active_topics"]} for r in rows if r["enabled"] and r["active_topics"] > 0]}
    return await _cached("trending_countries", {}, load, response)


@router.get("/sitemap", dependencies=[Depends(ip_limit)])
async def sitemap(response: Response, db=Depends(get_db)):
    async def load():
        docs = await sort_pub(db[SEO_ARTICLES].find(PUBLISHED)).limit(5000).to_list(length=5000)
        return {"items": [{"slug": d["live"]["slug"], "headline": d["live"]["content"]["headline"], "category": d["live"]["content"]["category_slug"], "country": d["geo"], "language": d["language"],
                           "published_at": iso(d["live"]["published_at"]), "updated_at": iso(d["live"]["updated_at"]),
                           "image": ((d["live"]["content"].get("featured_image") or {}).get("url"))} for d in docs]}
    return await _cached("sitemap", {}, load, response)


@router.get("/headlines/{headline_id}", dependencies=[Depends(ip_limit)])
async def headline(response: Response, headline_id: str = Path(..., pattern=r"^[a-f0-9]{24}$"), db=Depends(get_db)):
    """One saved news headline (kept even after its topic leaves the live feed) with the topic it belongs to."""
    async def load():
        d = await db[HEADLINES].find_one({"_id": headline_id})
        if not d:
            return None
        t = await db[TOPICS].find_one({"_id": d.get("topic_id")}) or d.get("trend") or {}   # "trend": saved by the website
        return {"id": d["_id"], "title": d["title"], "url": d["url"], "source": d.get("source"), "image": d.get("image"), "country": d.get("country"), "countries": d.get("countries", []),
                "category": d.get("category"), "keyword": d.get("keyword"), "first_seen": iso(d.get("first_seen")), "last_seen": iso(d.get("last_seen")),
                "topic": {"keyword": t.get("keyword"), "approx_traffic": t.get("approx_traffic"), "traffic_label": t.get("approx_traffic_label") or t.get("traffic_label"), "published_at": iso(t.get("published_at")),
                          "image": t.get("image")} if t else None}
    data = await _cached("headline", {"id": headline_id}, load, response)
    if data is None:
        raise HTTPException(404, "Headline not found")
    return data


@router.get("/post-cards/{article_id}", dependencies=[Depends(ip_limit)])
async def post_card(response: Response, article_id: str = Path(..., pattern=r"^[A-Za-z0-9_-]{1,64}$"), db=Depends(get_db)):
    """The text on a social post image; the website renders it at /post-image/{id}. Only what gets posted publicly anyway."""
    d = await db[DIST_CREATIONS].find_one({"_id": article_id})
    if not d or not d.get("headline"):
        raise HTTPException(404, "No post image for this story")
    response.headers["Cache-Control"] = CACHE
    story = await db[HEADLINES].find_one({"_id": article_id}, {"source": 1}) or {}      # our own articles have no publisher to name
    return {"headline": d["headline"], "tag": d.get("tag") or "", "facts": d.get("facts") or [], "style": d.get("style") or "photo", "image_url": d.get("image_url"),
            "highlight": d.get("highlight") or "", "summary": d.get("summary") or "", "source": story.get("source") or "", "date": iso(d.get("generated_at") or d.get("updated_at"))}


@router.get("/seo/keywords", dependencies=[Depends(ip_limit)])
async def seo_keywords(response: Response, limit: int = Query(30, ge=1, le=200), country: Optional[str] = Query(None, pattern=r"^[A-Za-z]{2}$"),
                       active: bool = Query(True), db=Depends(get_db)):
    """Trending keywords, rebuilt every 30 minutes by the scheduler. Traffic is Google Trends' lower-bound bucket, not search volume."""
    async def load():
        q: Dict[str, Any] = {"active": True} if active else {}
        if country:
            q["countries"] = country.upper()
        docs = await db[TREND_KEYWORDS].find(q).sort([("rank_score", -1), ("last_seen", -1)]).limit(limit).to_list(length=limit)
        return {"updated_at": iso(max((d["updated_at"] for d in docs), default=None)),
                "items": [{"keyword": d["keyword"], "slug": d["slug"], "countries": d["countries"], "approx_traffic": d["max_traffic"], "traffic_label": d.get("traffic_label"),
                           "headline_count": d["headline_count"], "category": d.get("category"), "last_seen": iso(d["last_seen"]), "active": d["active"]} for d in docs]}
    return await _cached("seo_keywords", {"limit": limit, "country": country, "active": active}, load, response)
