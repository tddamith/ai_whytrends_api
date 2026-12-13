"""Visitor behaviour. Called by the website's server only (never the browser), which has already filtered bots.
`behaviour:write` sends events (auth only, no per-key rate limit: every visitor goes through the website's one key);
`behaviour:read` reads profiles and erases a visitor."""
from fastapi import APIRouter, Depends, HTTPException, Path, Query

from app.core.database import get_db
from app.modules.auth.dependencies import rate_limited_scope, require_scope
from app.modules.auth.schemas import Principal
from app.modules.behaviour import service
from app.modules.behaviour.schemas import VISITOR_PATTERN, EventsIn

router = APIRouter(prefix="/api/v1/behaviour", tags=["behaviour"])
write = require_scope("behaviour:write")
read = rate_limited_scope("behaviour:read")
VISITOR = Path(..., pattern=VISITOR_PATTERN)


@router.post("/events", status_code=202)
async def events(body: EventsIn, _: Principal = Depends(write), db=Depends(get_db)):
    return {"accepted": await service.record(db, body.events)}


@router.get("/visitors")
async def visitors(page: int = Query(1, ge=1, le=10000), page_size: int = Query(20, ge=1, le=100),
                   _: Principal = Depends(read), db=Depends(get_db)):
    """Visitors, most recently active first."""
    return await service.visitors(db, page, page_size)


@router.get("/visitors/{visitor_id}")
async def visitor(visitor_id: str = VISITOR, _: Principal = Depends(read), db=Depends(get_db)):
    """How one visitor behaves and what they like."""
    out = await service.profile(db, visitor_id)
    if out is None:
        raise HTTPException(404, "Visitor not found")
    return out


@router.delete("/visitors/{visitor_id}")
async def forget(visitor_id: str = VISITOR, _: Principal = Depends(read), db=Depends(get_db)):
    """Erase everything held about a visitor (privacy requests)."""
    return {"deleted": await service.forget(db, visitor_id)}
