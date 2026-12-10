"""Per-article page-view counters, one document per article key in `article_views`.
The website's server calls these (never the browser): it has already filtered bots and repeat visits.
Auth only, no per-key rate limit: every visitor's view goes through the website's single key."""
from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pymongo import ReturnDocument

from app.core.database import ARTICLE_VIEWS, get_db, utcnow
from app.modules.auth.dependencies import require_scope
from app.modules.auth.schemas import Principal

router = APIRouter(prefix="/api/v1/views", tags=["views"])
read = require_scope("news:read")
KEY = Path(..., pattern=r"^[a-z0-9][a-z0-9-]{0,199}$")


@router.get("")
async def batch(keys: str = Query(..., max_length=4000, description="comma-separated article keys, at most 50"),
                _: Principal = Depends(read), db=Depends(get_db)):
    """Counts for several articles at once (list pages). Unknown keys come back as 0."""
    wanted = list(dict.fromkeys(k for k in keys.split(",") if k))[:50]
    if any(len(k) > 200 for k in wanted):
        raise HTTPException(422, "Invalid key")
    rows = {d["_id"]: d["views"] async for d in db[ARTICLE_VIEWS].find({"_id": {"$in": wanted}})}
    return {"items": {k: rows.get(k, 0) for k in wanted}}


@router.get("/{key}")
async def get_views(key: str = KEY, _: Principal = Depends(read), db=Depends(get_db)):
    d = await db[ARTICLE_VIEWS].find_one({"_id": key})
    return {"key": key, "views": d["views"] if d else 0}


@router.post("/{key}")
async def add_view(key: str = KEY, _: Principal = Depends(read), db=Depends(get_db)):
    """Counts one view (atomic $inc, creates the counter on first view) and returns the new total."""
    d = await db[ARTICLE_VIEWS].find_one_and_update(
        {"_id": key}, {"$inc": {"views": 1}, "$set": {"last_view_at": utcnow()}, "$setOnInsert": {"first_view_at": utcnow()}},
        upsert=True, return_document=ReturnDocument.AFTER)
    return {"key": key, "views": d["views"]}
