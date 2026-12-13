"""Adapter: published articles in the shape the Next.js article page already consumes (`StoryContent`, see web docs/news-page.md).
Point the web app at it with  NEWS_API_URL=https://<api>/api/public/v1/editorial
  GET /articles/{slug}     -> StoryContent (404 when unknown, unpublished, draft, rejected or scheduled)
  GET /articles?limit=100  -> StoryContent[]  (newest first)
Same whitelist as the rest of the public API: only the published snapshot is ever read."""
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response

from app.core.database import SEO_ARTICLES, SOCIAL_POSTS, get_db
from app.modules.collector.countries import COUNTRIES
from app.modules.seo.public import CACHE, PUBLISHED, iso, ip_limit, related_docs, sort_pub

router = APIRouter(prefix="/api/public/v1/editorial", tags=["public-editorial"])
# our category -> the web app's `section` key (existing five keep their names; the rest are added to the web Section type)
CATEGORY_SECTION = {"Weather": "weather", "Sports": "sport", "Business": "money", "Science": "science", "World": "world", "Politics": "politics", "Technology": "technology",
                    "Entertainment": "entertainment", "Health": "health", "Crime": "crime", "Disaster": "disaster", "Other": "other"}


def country_name(code: Optional[str]) -> Optional[str]:
    return (COUNTRIES.get(code or "") or {}).get("name") if code else None


def to_story(d: Dict[str, Any], related_slugs: List[str], card_url: Optional[str] = None) -> Dict[str, Any]:
    l, c = d["live"], d["live"]["content"]
    verified = [f for f in c.get("facts", []) if f.get("tier") == "verified"]
    sources = c.get("sources", [])
    pubs = sorted({s.get("publisher") for s in sources if s.get("publisher")})
    trend = country_name(l.get("trend_country"))
    img = c.get("featured_image")
    return {
        "slug": l["slug"], "section": CATEGORY_SECTION.get(c["category"], "other"), "region": country_name(d["geo"]), "tone": "default", "title": c["headline"], "seoTitle": c["seo_title"],
        "keyword": c.get("primary_keyword") or c["headline"], "dek": c["excerpt"], "volume": f"{len(sources)} sources checked", "trendNote": f"Trending in {trend}" if trend else "",
        "publishedAt": iso(l["published_at"]), "updatedAt": iso(l["updated_at"]), "readTime": f"{c.get('reading_minutes', 1)} min read", "author": (l.get("author") or {}).get("name") or "WhyTrends Desk",
        "revision": l["revision"], "leadLabel": (img or {}).get("alt") or (c.get("image_brief") or {}).get("alt_text") or "Featured image", "leadCaption": (c.get("image_brief") or {}).get("caption") or "",
        # the "why it is trending" block is only for trend-led stories; research-based articles carry their reasoning in the body
        "why": {"summary": "", "reasons": [], "meta": ""},
        "facts": [{"value": str(len(sources)), "label": "sources checked for this story"}, {"value": str(len(verified)), "label": "facts confirmed by two publishers"}],
        "body": [{"type": "html", "html": c["body_html"]}],
        "sources": [{"name": f"{s.get('publisher') or 'Source'}: {s.get('title') or s['url']}", "href": s["url"], "note": "News report"} for s in sources],
        "relatedKeywords": [], "related": related_slugs,
        # optional extensions (web StoryContent)
        "categoryName": c["category"], "categorySlug": c["category_slug"], "country": d["geo"], "language": d["language"], "breaking": bool(l.get("breaking")),
        "faqs": [{"question": f["question"], "answerHtml": f["answer_html"]} for f in c.get("faqs", [])], "image": img, "reportingNotes": c.get("uncertainty_notes", []),
        "tags": c.get("tags", []), "publishers": pubs, "ogCard": card_url,
    }


@router.get("/articles", dependencies=[Depends(ip_limit)])
async def stories(response: Response, limit: int = Query(100, ge=1, le=200), db=Depends(get_db)):
    response.headers["Cache-Control"] = CACHE
    docs = await sort_pub(db[SEO_ARTICLES].find(PUBLISHED)).limit(limit).to_list(length=limit)
    return [to_story(d, [x["live"]["slug"] for x in docs if x is not d][:3]) for d in docs]


@router.get("/articles/{slug}", dependencies=[Depends(ip_limit)])
async def story(response: Response, slug: str = Path(..., pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$", max_length=100), db=Depends(get_db)):
    response.headers["Cache-Control"] = CACHE
    d = await db[SEO_ARTICLES].find_one({**PUBLISHED, "live.slug": slug})
    if not d:
        raise HTTPException(404, "Article not found")
    made = await db[SOCIAL_POSTS].find_one({"_id": d["_id"]}, {"og_card_url": 1}) or {}
    return to_story(d, [x["live"]["slug"] for x in await related_docs(db, d, 3)], made.get("og_card_url"))
