"""Admin routes (scope `distribution:articles` + the signed-in admin's session) and one public read for the website's og:image."""
from typing import List, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Path, Response
from pydantic import BaseModel, Field

from app.core.database import SOCIAL_POSTS, get_db
from app.modules.auth.dependencies import require_scope
from app.modules.distribution.router import admin_session
from app.modules.seo.public import CACHE, ip_limit
from app.modules.social_posts import claude, service

router = APIRouter(prefix="/api/v1/distribution/social-posts", tags=["social-posts"], dependencies=[Depends(require_scope("distribution:articles")), Depends(admin_session)])
public_router = APIRouter(prefix="/api/public/v1", tags=["public"])
ID = Path(..., pattern=r"^[a-f0-9]{24}$")


class GenerateIn(BaseModel):
    instructions: str = Field("", max_length=500)


class EditIn(BaseModel):
    caption: str = Field(..., max_length=2000)
    hashtags: List[str] = Field(default_factory=list, max_length=10)


class PostIn(BaseModel):
    confirm_not_posted: bool = False


async def _state(db, article_id: str) -> dict:
    article = await service.load_article(db, article_id)
    if article is None:
        raise HTTPException(404, "Article not found")
    return {"configured": claude.configured(), "article": {k: article[k] for k in ("id", "kind", "title", "url", "published")},
            "post": service.view(await service.get(db, article_id))}


def _raise(e: service.SocialError):
    raise HTTPException(e.status, str(e))


@router.get("")
async def recent(db=Depends(get_db)):
    docs = await db[SOCIAL_POSTS].find({}).sort("queued_at", -1).limit(30).to_list(length=30)
    return {"configured": claude.configured(), "items": [service.view(d) for d in docs], "usage": await service.usage_by_day(db)}


@router.get("/{article_id}")
async def state(article_id: str = ID, db=Depends(get_db)):
    return await _state(db, article_id)


@router.post("/{article_id}/generate", status_code=202)
async def generate(body: GenerateIn, background: BackgroundTasks, article_id: str = ID, db=Depends(get_db)):
    try:
        await service.request_generate(db, article_id, body.instructions)
    except service.SocialError as e:
        _raise(e)
    background.add_task(service.run_one, db, article_id)      # start now; the scheduler picks it up if this process stops
    return await _state(db, article_id)


@router.patch("/{article_id}")
async def edit(body: EditIn, article_id: str = ID, db=Depends(get_db)):
    try:
        await service.edit(db, article_id, body.caption, body.hashtags)
    except service.SocialError as e:
        _raise(e)
    return await _state(db, article_id)


@router.post("/{article_id}/post")
async def post(body: PostIn, article_id: str = ID, db=Depends(get_db)):
    try:
        await service.post_to_facebook(db, article_id, body.confirm_not_posted)
    except service.SocialError as e:
        _raise(e)
    return await _state(db, article_id)


@public_router.get("/social-cards/{article_id}", dependencies=[Depends(ip_limit)])
async def social_card(response: Response, article_id: str = ID, db=Depends(get_db)):
    """The card to use as og:image. 200 with nulls when there is none, so the website can cache the answer."""
    d: Optional[dict] = await db[SOCIAL_POSTS].find_one({"_id": article_id}, {"og_card_url": 1, "card_headline": 1})
    response.headers["Cache-Control"] = CACHE
    return {"url": (d or {}).get("og_card_url"), "alt": (d or {}).get("card_headline")}
