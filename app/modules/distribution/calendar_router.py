"""Social distribution · Calendar. Same posts as the Publishing queue over time, so the same access rule:
a key with `distribution:queue` plus the admin's session in `X-Admin-Session`."""
import datetime as dt
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel, model_validator

from app.core.database import get_db
from app.modules.auth.dependencies import require_scope
from app.modules.distribution import calendar
from app.modules.distribution.router import admin_session

router = APIRouter(prefix="/api/v1/distribution/calendar", tags=["distribution"],
                   dependencies=[Depends(require_scope("distribution:queue")), Depends(admin_session)])
Platform = Literal["facebook", "instagram", "x", "linkedin", "pinterest", "reddit"]
ERRORS = {"not_found": (404, "Post not found"), "locked": (409, "Published, failed or already going out, so it can’t be moved"),
          "past": (422, "Pick a time in the future")}


class MoveIn(BaseModel):
    date: Optional[dt.date] = None       # drag to another day: keeps the post's local time of day
    at: Optional[dt.datetime] = None     # or an exact time (with a timezone)
    tz: str = "UTC"                      # IANA zone the calendar is shown in, e.g. Asia/Colombo

    @model_validator(mode="after")
    def _one(self):
        if (self.date is None) == (self.at is None):
            raise ValueError("send either date or at")
        if self.at is not None and self.at.tzinfo is None:
            raise ValueError("at needs a timezone, e.g. 2026-12-14T09:00:00Z")
        return self


def _check(res: dict) -> dict:
    if res["status"] in ERRORS:
        code, msg = ERRORS[res["status"]]
        raise HTTPException(code, msg)
    return res


@router.get("")
async def view(start: dt.date, end: dt.date, tz: str = Query("UTC", max_length=64), platform: Optional[Platform] = None, db=Depends(get_db)):
    try:
        return await calendar.month_view(db, start, end, tz, platform)
    except calendar.BadRange as e:
        raise HTTPException(422, str(e))


@router.patch("/posts/{send_id}")
async def move(body: MoveIn, send_id: str = Path(pattern=r"^[0-9a-f]{1,32}$"), db=Depends(get_db)):
    try:
        return _check(await calendar.reschedule(db, send_id, body.at, body.date, body.tz))
    except calendar.BadRange as e:
        raise HTTPException(422, str(e))


@router.delete("/posts/{send_id}")
async def cancel(send_id: str = Path(pattern=r"^[0-9a-f]{1,32}$"), db=Depends(get_db)):
    return _check(await calendar.cancel(db, send_id))
