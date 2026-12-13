"""Visitor behaviour: store events, then work out what each visitor does and likes.
Profiles are computed from the events when asked for, so there is nothing else to keep in step or to erase."""
import re
from collections import Counter, defaultdict
from datetime import timedelta
from typing import Any, Dict, List, Optional

from app.core.config import get_settings
from app.core.database import SEO_ARTICLES, VISITOR_EVENTS, aggregate, aware, utcnow
from app.modules.behaviour.schemas import EventIn

WEIGHTS = {"view": 1.0, "click": 2.0, "read": 2.0, "search": 3.0, "share": 4.0}   # how strongly each action shows interest
HALF_LIFE_DAYS = 30                       # a month-old action counts half as much as one today
SHORT_READ_SECONDS = 10                   # a shorter "read" was a bounce: it counts like a view
SESSION_GAP = timedelta(minutes=30)
MAX_EVENTS = 2000                         # newest events used for one profile
# Email addresses and long numbers (phone, card) typed into search are not kept.
PERSONAL = re.compile(r"\S+@\S+|\+?\d(?:[\s-]?\d){6,}")


def clean_query(text: str) -> str:
    return " ".join(PERSONAL.sub(" ", text).lower().split())


async def _articles(db, keys: List[str]) -> Dict[str, Dict[str, Any]]:
    """Published articles behind the keys (a key is a slug or an article id), to fill in what the event did not say."""
    if not keys:
        return {}
    cursor = db[SEO_ARTICLES].find({"publication.state": "published", "live": {"$ne": None},
                                    "$or": [{"live.slug": {"$in": keys}}, {"_id": {"$in": keys}}]})
    found: Dict[str, Dict[str, Any]] = {}
    for d in await cursor.to_list(length=len(keys) * 2):
        found[d["live"]["slug"]] = found[str(d["_id"])] = d
    return found


async def record(db, events: List[EventIn]) -> int:
    known = await _articles(db, list({e.key for e in events if e.key}))
    now = utcnow()
    expires = now + timedelta(days=get_settings().behaviour_retention_days)
    rows = []
    for e in events:
        article = known.get(e.key) if e.key else None
        content = (article or {}).get("live", {}).get("content", {})
        country = e.country or (article or {}).get("geo")
        rows.append({"visitor_id": e.visitor_id, "type": e.type, "key": e.key,
                     "query": (clean_query(e.query) or None) if e.query else None,
                     "category": e.category or content.get("category_slug"), "country": country.upper() if country else None,
                     "keyword": content.get("primary_keyword"), "tags": content.get("tags") or [],
                     "seconds": e.seconds, "at": now, "expires_at": expires})
    await db[VISITOR_EVENTS].insert_many(rows)
    return len(rows)


def _ranked(scores: Dict[str, float], counts: Counter, limit: int = 10) -> List[Dict[str, Any]]:
    total = sum(scores.values())
    top = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
    return [{"name": name, "share": round(score / total, 3), "events": counts[name]} for name, score in top]


def _interests(events: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    fields = {"categories": lambda e: [e.get("category")], "countries": lambda e: [e.get("country")],
              "topics": lambda e: [e.get("keyword")], "tags": lambda e: e.get("tags") or [], "searches": lambda e: [e.get("query")]}
    scores = {name: defaultdict(float) for name in fields}
    counts = {name: Counter() for name in fields}
    now = utcnow()
    for e in events:
        weight = WEIGHTS[e["type"]]
        if e["type"] == "read" and e.get("seconds") is not None and e["seconds"] < SHORT_READ_SECONDS:
            weight = WEIGHTS["view"]
        weight *= 0.5 ** (max((now - e["at"]).total_seconds(), 0) / 86400 / HALF_LIFE_DAYS)
        for name, values in fields.items():
            for value in values(e):
                if value:
                    scores[name][value] += weight
                    counts[name][value] += 1
    return {name: _ranked(scores[name], counts[name]) for name in fields}


def _habits(events: List[Dict[str, Any]]) -> Dict[str, Any]:
    """`events` newest first."""
    times = [e["at"] for e in reversed(events)]
    days = len({t.date() for t in times})
    reads = [e["seconds"] for e in events if e["type"] == "read" and e.get("seconds") is not None]
    hours = Counter(t.hour for t in times)
    return {"loyalty": "loyal" if days >= 5 else "returning" if days >= 2 else "new",
            "first_seen": times[0], "last_seen": times[-1], "active_days": days,
            "visits": 1 + sum(1 for a, b in zip(times, times[1:]) if b - a > SESSION_GAP),
            "events_by_type": dict(Counter(e["type"] for e in events)),
            "articles_seen": len({e["key"] for e in events if e.get("key")}),
            "average_read_seconds": round(sum(reads) / len(reads)) if reads else None,
            "busiest_hours_utc": [h for h, _ in sorted(hours.items(), key=lambda kv: (-kv[1], kv[0]))[:3]]}


async def profile(db, visitor_id: str) -> Optional[Dict[str, Any]]:
    cursor = db[VISITOR_EVENTS].find({"visitor_id": visitor_id}).sort("at", -1).limit(MAX_EVENTS)
    events = await cursor.to_list(length=MAX_EVENTS)
    if not events:
        return None
    for e in events:
        e["at"] = aware(e["at"])
    return {"visitor_id": visitor_id, "behaviour": _habits(events), "likes": _interests(events),
            "recent": [{k: e.get(k) for k in ("type", "key", "query", "category", "country", "seconds", "at")} for e in events[:20]],
            "events_used": len(events), "truncated": len(events) == MAX_EVENTS}


async def visitors(db, page: int, page_size: int) -> Dict[str, Any]:
    group = {"$group": {"_id": "$visitor_id", "events": {"$sum": 1}, "first_seen": {"$min": "$at"}, "last_seen": {"$max": "$at"}}}
    rows = await aggregate(db[VISITOR_EVENTS], [group, {"$sort": {"last_seen": -1, "_id": 1}},
                                                {"$skip": (page - 1) * page_size}, {"$limit": page_size}], length=page_size)
    count = await aggregate(db[VISITOR_EVENTS], [{"$group": {"_id": "$visitor_id"}}, {"$count": "n"}], length=1)
    total = count[0]["n"] if count else 0
    return {"items": [{"visitor_id": r["_id"], "events": r["events"], "first_seen": aware(r["first_seen"]),
                       "last_seen": aware(r["last_seen"])} for r in rows],
            "total": total, "page": page, "page_size": page_size, "pages": max(1, -(-total // page_size))}


async def forget(db, visitor_id: str) -> int:
    return (await db[VISITOR_EVENTS].delete_many({"visitor_id": visitor_id})).deleted_count
