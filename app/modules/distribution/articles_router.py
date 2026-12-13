"""Social distribution · Article distribution. A key with `distribution:articles` plus the admin's session in `X-Admin-Session`."""
from datetime import datetime
from typing import List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel, Field

from app.core.database import get_db
from app.modules.auth.dependencies import require_scope
from app.modules.distribution import articles
from app.modules.distribution.router import admin_session

router = APIRouter(prefix="/api/v1/distribution/articles", tags=["distribution"],
                   dependencies=[Depends(require_scope("distribution:articles")), Depends(admin_session)])


class ShareIn(BaseModel):
    article_ids: List[str] = Field(min_length=1, max_length=50)
    account_ids: Optional[List[str]] = Field(default=None, max_length=50)   # omit = every healthy account
    at: Optional[datetime] = None                                           # omit or past = share now; future = schedule (needs a timezone)


class ExcludeIn(BaseModel):
    article_ids: List[str] = Field(min_length=1, max_length=200)
    excluded: bool = True


@router.get("")
async def list_articles(country: Optional[str] = Query(None, pattern=r"^[A-Z]{2}$"), category: Optional[str] = Query(None, max_length=60),
                        status: Optional[Literal["not_shared", "scheduled", "partly_shared", "published", "failed", "excluded"]] = None,
                        q: Optional[str] = Query(None, max_length=100), limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                        db=Depends(get_db)):
    return await articles.list_articles(db, country, category, status, q, limit, offset)


@router.post("/share")
async def share(body: ShareIn, db=Depends(get_db)):
    if body.at is not None and body.at.tzinfo is None:
        raise HTTPException(422, "at needs a timezone, e.g. 2026-12-13T15:00:00Z")
    return await articles.share(db, list(dict.fromkeys(body.article_ids)), body.account_ids, body.at)


@router.post("/exclude")
async def exclude(body: ExcludeIn, db=Depends(get_db)):
    return await articles.set_excluded(db, list(dict.fromkeys(body.article_ids)), body.excluded)


@router.get("/{article_id}/preview")
async def preview(article_id: str = Path(pattern=r"^[A-Za-z0-9_-]{1,64}$"), db=Depends(get_db)):
    out = await articles.preview(db, article_id)
    if out is None:
        raise HTTPException(404, "Published article not found")
    return out
