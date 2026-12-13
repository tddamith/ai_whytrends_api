"""Social distribution · Publishing queue. Same access rule as Connected accounts: a key with `distribution:queue`
plus the signed-in admin's session in `X-Admin-Session`. Every action returns the refreshed page data (same shape as GET)."""
from typing import Dict, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel, Field, field_validator

from app.core.database import get_db
from app.modules.auth.dependencies import require_scope
from app.modules.distribution import queue
from app.modules.distribution.router import admin_session

router = APIRouter(prefix="/api/v1/distribution/queue", tags=["distribution"],
                   dependencies=[Depends(require_scope("distribution:queue")), Depends(admin_session)])


class PauseIn(BaseModel):
    paused: bool


class CountryIn(BaseModel):
    on: bool


class PinIn(BaseModel):
    pinned: bool = True


class RulesIn(BaseModel):
    weights: Optional[Dict[str, int]] = None        # volume, growth, freshness, coverage (0-100 each)
    threshold: Optional[int] = Field(default=None, ge=0, le=100)
    per_hour: Optional[int] = Field(default=None, ge=1, le=12)
    gap_minutes: Optional[int] = Field(default=None, ge=5, le=60)
    hours_ahead: Optional[int] = Field(default=None, ge=1, le=12)
    source: Optional[Literal["trending", "keywords"]] = None   # trending = each country's current top searches; keywords = scored list
    top_n: Optional[int] = Field(default=None, ge=1, le=30)
    max_per_day: Optional[int] = Field(default=None, ge=0, le=200)     # 0 = no limit

    @field_validator("weights")
    @classmethod
    def _weights(cls, v):
        if v is None:
            return v
        if set(v) != set(queue.DEFAULTS["weights"]) or any(not 0 <= x <= 100 for x in v.values()) or sum(v.values()) == 0:
            raise ValueError("weights needs volume, growth, freshness and coverage, each 0-100, not all 0")
        return v


@router.get("")
async def page(db=Depends(get_db)):
    return await queue.queue_view(db)


@router.post("/pause")
async def pause(body: PauseIn, db=Depends(get_db)):
    await queue.set_paused(db, body.paused)
    return await queue.queue_view(db)


@router.post("/rebuild")
async def rebuild(db=Depends(get_db)):
    await queue.rebuild(db, "manual")
    return await queue.queue_view(db)


@router.put("/countries/{code}")
async def country(body: CountryIn, code: str = Path(pattern=r"^[A-Z]{2}$"), db=Depends(get_db)):
    if not await queue.set_country(db, code, body.on):
        raise HTTPException(404, "Unknown country")
    return await queue.queue_view(db)


@router.put("/rules")
async def rules(body: RulesIn, db=Depends(get_db)):
    fields = body.model_dump(exclude_none=True)
    if "per_hour" in fields or "gap_minutes" in fields:
        cfg = {**(await queue.get_config(db)), **fields}
        if cfg["per_hour"] * cfg["gap_minutes"] > 60:
            raise HTTPException(422, f"{cfg['per_hour']} posts {cfg['gap_minutes']} minutes apart don’t fit in an hour: "
                                     f"at most {60 // cfg['gap_minutes']} an hour at that gap.")
    if fields:
        await queue.set_rules(db, fields)
    return await queue.queue_view(db)


class PublishNowIn(BaseModel):
    key: str = Field(min_length=8, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")   # idempotency key: one per click, reused on retries of the same request


ITEM = Path(min_length=1, max_length=64)


@router.post("/items/{item_id}/publish-now")
async def publish_now(body: PublishNowIn, item_id: str = ITEM, db=Depends(get_db)):
    """"Post now" (skips the slot; other posts keep theirs) and "Retry" (sends failed posts again). Idempotent per key."""
    res = await queue.publish_now(db, item_id, body.key)
    if res is None:
        raise HTTPException(404, "This post is no longer in the queue. Reload the page.")
    if res == "no_account":
        raise HTTPException(409, "No account is connected for this post, so there is nothing to send.")
    if res == "nothing":
        raise HTTPException(409, "This post is already out or going out.")
    return {**(await queue.queue_view(db)), "repeat": res == "repeat"}


@router.post("/items/{item_id}/skip")
async def skip(item_id: str = Path(min_length=1, max_length=64), db=Depends(get_db)):
    res = await queue.skip(db, item_id)
    if res is None:
        raise HTTPException(404, "Queue item not found")
    if res == "locked":
        raise HTTPException(409, "Already going out, so it can’t be skipped")
    return await queue.queue_view(db)


@router.put("/keywords/{keyword_id}/pin")
async def pin(body: PinIn, keyword_id: str = Path(min_length=1, max_length=200), db=Depends(get_db)):
    if await queue.pin(db, keyword_id, body.pinned) is None:
        raise HTTPException(404, "Keyword not found")
    return await queue.queue_view(db)
