"""Social distribution · Calendar: every post (one per account) over a date range, grouped by day in the admin's time zone,
plus reschedule (drag to another day) and cancel for posts that have not gone out yet.

Posts are the queue's sends: autopilot slots (built a few hours ahead) and hand shares/schedules from Article distribution.
Rescheduling an autopilot post turns it into a hand-scheduled one, so the hourly rebuild no longer moves or drops it."""
import secrets
from datetime import date, datetime, time, timedelta
from typing import Dict, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.core.database import DIST_QUEUE, DIST_SENDS, aware, utcnow
from app.modules.distribution import queue

MAX_DAYS = 62
MOVABLE = "queued"
# send status -> calendar status (the legend). Cancelled posts are not shown.
CAL_STATUS = {"queued": "scheduled", "sending": "sending", "published": "published", "failed": "failed", "missed": "missed"}


class BadRange(ValueError):
    pass


def zone(tz: str) -> ZoneInfo:
    try:
        return ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError) as e:
        raise BadRange(f"Unknown time zone: {tz}") from e


def bounds(start: date, end: date, tz: ZoneInfo):
    if end < start:
        raise BadRange("end is before start")
    if (end - start).days + 1 > MAX_DAYS:
        raise BadRange(f"At most {MAX_DAYS} days at a time")
    return datetime.combine(start, time.min, tz), datetime.combine(end + timedelta(days=1), time.min, tz)


def _post(s: dict, item: dict, paused: bool, now: datetime, tz: ZoneInfo) -> dict:
    at = aware(s["at"])
    status = CAL_STATUS[s["status"]]
    if status == "scheduled" and paused and s.get("source") != "manual" and at <= now:
        status = "held"                                   # autopilot post waiting for Resume
    art = item.get("article") or {}
    return {"id": s["_id"], "item_id": s["item_id"], "at": at, "day": at.astimezone(tz).date().isoformat(), "platform": s["platform"],
            "account_id": s["account_id"], "account_name": s["account_name"], "status": status,
            "source": s.get("source") or item.get("source") or "autopilot", "keyword": item.get("keyword"),
            "article": {"id": art.get("id"), "slug": art.get("slug"), "headline": art.get("headline")},
            "post_url": s.get("post_url"), "error": s.get("error"), "movable": s["status"] == MOVABLE and at > now}


async def month_view(db, start: date, end: date, tz_name: str = "UTC", platform: Optional[str] = None) -> dict:
    tz = zone(tz_name)
    lo, hi = bounds(start, end, tz)
    now = utcnow()
    q: Dict = {"at": {"$gte": lo, "$lt": hi}, "status": {"$in": list(CAL_STATUS)}}
    if platform:
        q["platform"] = platform
    sends = await db[DIST_SENDS].find(q).sort("at", 1).to_list(length=20000)
    items = {i["_id"]: i for i in await db[DIST_QUEUE].find({"_id": {"$in": list({s["item_id"] for s in sends})}}).to_list(length=20000)}
    paused = (await queue.get_config(db))["paused"]
    posts = [_post(s, items.get(s["item_id"], {}), paused, now, tz) for s in sends]
    days = []
    d = start
    while d <= end:
        mine = [p for p in posts if p["day"] == d.isoformat()]
        days.append({"date": d.isoformat(), "total": len(mine), **{k: sum(p["status"] == k for p in mine) for k in ("published", "scheduled", "failed")}})
        d += timedelta(days=1)
    totals: Dict[str, int] = {}
    for p in posts:
        totals[p["status"]] = totals.get(p["status"], 0) + 1
    return {"range": {"start": start.isoformat(), "end": end.isoformat(), "tz": tz_name, "from": lo, "to": hi},
            "today": now.astimezone(tz).date().isoformat(), "posts": posts, "days": days, "totals": totals}


async def _detach(db, send: dict, new_at: datetime) -> None:
    """Gives the send its own hand-scheduled item at new_at. The old item is removed if nothing else is left on it."""
    item = await db[DIST_QUEUE].find_one({"_id": send["item_id"]}) or {}
    new_id = secrets.token_hex(8)
    await db[DIST_QUEUE].insert_one({"_id": new_id, "source": "manual", "slot_at": new_at, "keyword_id": item.get("keyword_id"), "keyword": item.get("keyword"),
                                     "article": item.get("article"), "started": False, "created_at": utcnow(), "moved_from": send["item_id"]})
    await db[DIST_SENDS].update_one({"_id": send["_id"]}, {"$set": {"item_id": new_id, "at": new_at, "source": "manual"}})
    if item and await db[DIST_SENDS].count_documents({"item_id": item["_id"]}) == 0:
        await db[DIST_QUEUE].delete_one({"_id": item["_id"]})


async def reschedule(db, send_id: str, at: Optional[datetime] = None, day: Optional[date] = None, tz_name: str = "UTC") -> dict:
    """Move one post. `day` keeps its local time of day (drag to another day); `at` sets an exact time.
    Returns {"status": ok | not_found | locked | past} and the post."""
    send = await db[DIST_SENDS].find_one({"_id": send_id})
    if send is None or send["status"] not in CAL_STATUS:
        return {"status": "not_found"}
    now = utcnow()
    if send["status"] != MOVABLE or aware(send["at"]) <= now:
        return {"status": "locked"}
    tz = zone(tz_name)
    if day is not None:
        local = aware(send["at"]).astimezone(tz)
        new_at = datetime.combine(day, local.time().replace(tzinfo=None), tz)
    else:
        new_at = aware(at)
    new_at = new_at.astimezone(aware(send["at"]).tzinfo)
    if new_at <= now:
        return {"status": "past"}
    # claim it while still queued, so the publisher cannot pick it up mid-move
    claimed = await db[DIST_SENDS].find_one_and_update({"_id": send_id, "status": MOVABLE}, {"$set": {"status": "moving"}})
    if claimed is None:
        return {"status": "locked"}
    try:
        await _detach(db, claimed, new_at)
    finally:
        await db[DIST_SENDS].update_one({"_id": send_id}, {"$set": {"status": MOVABLE}})
    return {"status": "ok", "post": await _one(db, send_id, tz)}


async def cancel(db, send_id: str) -> dict:
    send = await db[DIST_SENDS].find_one({"_id": send_id})
    if send is None or send["status"] not in CAL_STATUS:
        return {"status": "not_found"}
    res = await db[DIST_SENDS].update_one({"_id": send_id, "status": MOVABLE},
                                          {"$set": {"status": "cancelled", "error": "Cancelled from the calendar.", "finished_at": utcnow()}})
    if res.modified_count != 1:
        return {"status": "locked"}
    if await db[DIST_SENDS].count_documents({"item_id": send["item_id"], "status": {"$ne": "cancelled"}}) == 0:
        await db[DIST_QUEUE].update_one({"_id": send["item_id"]}, {"$set": {"started": True}})   # keep the slot from being refilled mid-hour
    return {"status": "ok"}


async def _one(db, send_id: str, tz: ZoneInfo) -> dict:
    s = await db[DIST_SENDS].find_one({"_id": send_id})
    item = await db[DIST_QUEUE].find_one({"_id": s["item_id"]}) or {}
    return _post(s, item, (await queue.get_config(db))["paused"], utcnow(), tz)
