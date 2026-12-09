"""Public, read-only: 'Trending on social' for the homepage. No API key, per-IP rate limit (shared with the public API)."""
from fastapi import APIRouter, Depends, HTTPException, Query, Response

from app.core.config import get_settings
from app.core.redis import cached_json
from app.modules.seo.public import CACHE, ip_limit
from app.modules.social import service

router = APIRouter(prefix="/api/public/v1/social", tags=["public"])


@router.get("/trending", dependencies=[Depends(ip_limit)])
async def trending(response: Response, limit: int = Query(10, ge=1, le=25)):
    try:
        data = await cached_json("social_reddit", {"sub": get_settings().social_reddit_subreddits},
                                 service.trending_posts, ttl=get_settings().social_cache_seconds)
    except service.SocialUnavailable:
        raise HTTPException(503, "Social trends are temporarily unavailable", headers={"Retry-After": "60"})
    response.headers["Cache-Control"] = CACHE
    return {**data, "items": data["items"][:limit]}
