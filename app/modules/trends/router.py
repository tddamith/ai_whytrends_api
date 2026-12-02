from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query

from app.core.database import get_db
from app.core.redis import cached_json
from app.modules.auth.dependencies import rate_limited_scope
from app.modules.auth.schemas import Principal
from app.modules.collector import service as collector
from app.modules.trends import service
from app.modules.trends.schemas import CATEGORIES, CollectRequest

router = APIRouter(prefix="/api/v1/trends", tags=["trends"])
read = rate_limited_scope("trends:read")
collect_scope = rate_limited_scope("trends:collect")
TID = Path(..., pattern=r"^[a-f0-9]{24}$")


@router.get("")
async def list_trends(
    country: Optional[str] = Query(None, pattern=r"^[A-Za-z]{2}$"),
    category: Optional[str] = Query(None, pattern="^(" + "|".join(CATEGORIES) + ")$"),
    source: Optional[str] = Query(None, pattern=r"^[a-z0-9_\-]{1,40}$"),
    q: Optional[str] = Query(None, max_length=100),
    active_only: bool = True, hours: Optional[int] = Query(None, ge=1, le=720),
    sort: str = Query("last_seen", pattern="^(last_seen|first_seen|approx_traffic|news_count|observation_count)$"),
    order: str = Query("desc", pattern="^(asc|desc)$"),
    page: int = Query(1, ge=1, le=10000), page_size: int = Query(20, ge=1, le=100),
    _: Principal = Depends(read), db=Depends(get_db)):
    params = dict(country=country.upper() if country else None, category=category, source=source, q=q,
                  active_only=active_only, hours=hours, sort=sort, order=order, page=page, page_size=page_size)
    return await cached_json("list", params, lambda: service.list_topics(db, **params))


# Fixed paths are declared BEFORE "/{id}" so they are never captured as an id.
@router.get("/worldwide/top10")
async def worldwide_top10(_: Principal = Depends(read), db=Depends(get_db)):
    return await cached_json("top10", {}, lambda: service.worldwide_top10(db))


@router.get("/countries")
async def countries(_: Principal = Depends(read), db=Depends(get_db)):
    return await cached_json("countries", {}, lambda: service.countries(db))


@router.get("/statistics")
async def statistics(_: Principal = Depends(read), db=Depends(get_db)):
    return await cached_json("stats", {}, lambda: service.statistics(db))


@router.get("/collect/status")
async def collect_status(_: Principal = Depends(read), db=Depends(get_db)):
    return await service.collection_status(db)  # never cached: the dashboard polls it


@router.post("/collect", status_code=202)
async def collect(body: Optional[CollectRequest] = None, who: Principal = Depends(collect_scope), db=Depends(get_db)):
    """Start a collection in the background. Poll GET /collect/status for progress."""
    body = body or CollectRequest()
    if await collector.is_run_active(db):
        raise HTTPException(409, "A collection is already running")
    run_id = await collector.start_run(db, "manual", body.countries, body.sources)
    collector.spawn(collector.run_collection(db, run_id, "manual", body.countries, body.sources))
    return {"run_id": run_id, "status": "running"}


@router.get("/history/{tid}")
async def trend_history(tid: str = TID, hours: int = Query(168, ge=1, le=720),
                        _: Principal = Depends(read), db=Depends(get_db)):
    return await cached_json("history", {"id": tid, "hours": hours}, lambda: service.history(db, tid, hours))


@router.get("/{tid}")
async def trend_detail(tid: str = TID, _: Principal = Depends(read), db=Depends(get_db)):
    return await cached_json("detail", {"id": tid}, lambda: service.get_topic(db, tid))
