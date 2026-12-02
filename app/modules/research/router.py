import math
from datetime import timedelta
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel, Field

from app.core.config import get_settings
from app.core.database import RESEARCH_REPORTS, get_db, utcnow
from app.modules.auth.dependencies import rate_limited_scope
from app.modules.auth.schemas import Principal
from app.modules.collector.service import spawn
from app.modules.news.router import load_trend
from app.modules.research import pipeline

router = APIRouter(prefix="/api/v1/research", tags=["research"])
read, run, review_scope = rate_limited_scope("research:read"), rate_limited_scope("research:run"), rate_limited_scope("research:review")
HEX = r"^[a-f0-9]{24}$"


class StartRequest(BaseModel):
    use_gdelt: bool = True
    force: bool = False


class ReviewRequest(BaseModel):
    decision: str = Field(pattern="^(approve|reject)$")
    note: Optional[str] = Field(default=None, max_length=500)


@router.get("")
async def list_reports(trend_id: Optional[str] = Query(None, pattern=HEX), status: Optional[str] = Query(None, pattern="^(queued|running|completed|partial|failed|needs_review|rejected)$"),
                       page: int = Query(1, ge=1, le=1000), page_size: int = Query(20, ge=1, le=100), _: Principal = Depends(read), db=Depends(get_db)):
    q: Dict[str, Any] = {}
    if trend_id:
        q["trend_id"] = trend_id
    if status:
        q["status"] = status
    total = await db[RESEARCH_REPORTS].count_documents(q)
    docs = await db[RESEARCH_REPORTS].find(q).sort("created_at", -1).skip((page - 1) * page_size).limit(page_size).to_list(length=page_size)
    slim = [{k: v for k, v in pipeline.public(d).items() if k in ("id", "trend_id", "topic", "trend_country", "event", "category", "event_location", "status",
                                                                  "research_status", "sources_count", "requires_review", "created_at", "finished_at", "attempt")} for d in docs]
    return {"items": slim, "total": total, "page": page, "page_size": page_size, "pages": max(1, math.ceil(total / page_size))}


@router.post("/{trend_id}", status_code=202)
async def start(trend_id: str = Path(..., pattern=HEX), body: Optional[StartRequest] = None, who: Principal = Depends(run), db=Depends(get_db)):
    """Launch research for a collected trend. Runs in the background; poll GET /research/{id}."""
    body = body or StartRequest()
    trend = await load_trend(db, trend_id)
    busy = await pipeline.is_running(db, trend_id)
    if busy:
        raise HTTPException(409, {"message": "Research for this trend is already running", "research_id": busy})
    if not body.force:   # re-use a recent finished report instead of re-spending fetches and AI tokens
        since = utcnow() - timedelta(hours=get_settings().research_reuse_hours)
        recent = await db[RESEARCH_REPORTS].find_one({"trend_id": trend_id, "status": {"$in": ["completed", "needs_review"]}, "finished_at": {"$gte": since}},
                                                     sort=[("finished_at", -1)])
        if recent:
            return {"research_id": recent["_id"], "status": recent["status"], "reused": True}
    rid = await pipeline.create_report(db, trend)
    spawn(pipeline.run_pipeline(db, rid, body.use_gdelt))
    return {"research_id": rid, "status": "queued", "reused": False}


@router.get("/{rid}")
async def get_report(rid: str = Path(..., pattern=HEX), _: Principal = Depends(read), db=Depends(get_db)):
    d = await db[RESEARCH_REPORTS].find_one({"_id": rid})
    if not d:
        raise HTTPException(404, "Research report not found")
    return pipeline.public(d)


@router.post("/{rid}/retry", status_code=202)
async def retry(rid: str = Path(..., pattern=HEX), body: Optional[StartRequest] = None, who: Principal = Depends(run), db=Depends(get_db)):
    """Re-run a failed or partial report (e.g. after configuring the OpenAI key). Keeps the same id; attempt increments."""
    body = body or StartRequest()
    d = await db[RESEARCH_REPORTS].find_one({"_id": rid})
    if not d:
        raise HTTPException(404, "Research report not found")
    if d["status"] not in ("failed", "partial"):
        raise HTTPException(409, f"Only failed or partial reports can be retried (this one is {d['status']})")
    busy = await pipeline.is_running(db, d["trend_id"])
    if busy:
        raise HTTPException(409, {"message": "Research for this trend is already running", "research_id": busy})
    trend = await load_trend(db, d["trend_id"])
    await pipeline.create_report(db, trend, attempt=d.get("attempt", 1) + 1, report_id=rid)
    spawn(pipeline.run_pipeline(db, rid, body.use_gdelt))
    return {"research_id": rid, "status": "queued", "attempt": d.get("attempt", 1) + 1}


@router.post("/{rid}/review")
async def review(body: ReviewRequest, rid: str = Path(..., pattern=HEX), who: Principal = Depends(review_scope), db=Depends(get_db)):
    """Human sign-off for reports flagged as sensitive / high-impact. Separate scope: do not give it to the dashboard key."""
    d = await db[RESEARCH_REPORTS].find_one({"_id": rid})
    if not d:
        raise HTTPException(404, "Research report not found")
    if d["status"] != "needs_review":
        raise HTTPException(409, f"Report is {d['status']}, not awaiting review")
    approved = body.decision == "approve"
    await db[RESEARCH_REPORTS].update_one({"_id": rid}, {"$set": {
        "status": "completed" if approved else "rejected", "updated_at": utcnow(),
        "review": {"status": "approved" if approved else "rejected", "by": who.name, "at": utcnow(), "note": body.note}}})
    return pipeline.public(await db[RESEARCH_REPORTS].find_one({"_id": rid}))
