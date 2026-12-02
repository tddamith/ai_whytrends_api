"""Read-side queries. Every filter is built from validated values + an allowlist: no caller-supplied Mongo operators."""
import math
import re
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from fastapi import HTTPException

from app.core.config import get_settings
from app.core.database import aggregate, COLLECTION_LOGS, COUNTRIES, DATA_SOURCES, SNAPSHOTS, TOPICS, aware, utcnow
from app.modules.collector.metrics import compute_metrics
from app.modules.collector.normalize import normalize_keyword
from app.modules.trends.schemas import TRAFFIC_NOTE

ID_RE = re.compile(r"^[a-f0-9]{24}$")
SORTS = {"last_seen", "first_seen", "approx_traffic", "news_count", "observation_count"}
METHODOLOGY = ("Unofficial cross-country aggregation of the countries this service tracks. Ranked by how many tracked "
               "countries a topic is currently trending in, then by the highest single-country traffic bucket, then by "
               "related news. It is NOT an official global Google ranking and no worldwide search volume is computed or implied.")


def iso(v: Any) -> Any:
    return v.isoformat() if isinstance(v, datetime) else v


def topic_out(d: Dict[str, Any], detail: bool = False) -> Dict[str, Any]:
    out = {
        "id": d["_id"], "keyword": d["keyword"], "country": d["country"], "category": d.get("category"),
        "category_source": d.get("category_source"), "sources": sorted(d.get("sources", [])),
        "approx_traffic": d.get("approx_traffic"), "approx_traffic_label": d.get("approx_traffic_label"),
        "mentions": d.get("mentions"), "published_at": iso(d.get("published_at")),
        "first_seen": iso(d.get("first_seen")), "last_seen": iso(d.get("last_seen")),
        "observation_count": d.get("observation_count", 0), "frequency_24h": d.get("frequency_24h"),
        "growth_pct": d.get("growth_pct"), "growth_status": d.get("growth_status", "insufficient_data"),
        "news_count": d.get("news_count", len(d.get("news", []))), "source_url": d.get("source_url"),
        "last_rank": d.get("last_rank"), "image": d.get("image"),
    }
    if detail:
        out["news"] = d.get("news", [])
        out["traffic_note"] = TRAFFIC_NOTE
    return out


def _active_cutoff(hours: Optional[int] = None) -> datetime:
    return utcnow() - timedelta(hours=hours or get_settings().active_window_hours)


async def list_topics(db, *, country, category, source, q, active_only, hours, sort, order, page, page_size) -> Dict:
    query: Dict[str, Any] = {}
    if country:
        query["country"] = country
    if category:
        query["category"] = category
    if source:
        query["sources"] = source
    if q:
        norm = normalize_keyword(q)
        # a search that is only punctuation matches nothing (it must not silently turn into "match everything")
        query["normalized_keyword"] = {"$regex": re.escape(norm)} if norm else {"$in": []}
    if active_only:
        query["last_seen"] = {"$gte": _active_cutoff(hours)}
    total = await db[TOPICS].count_documents(query)
    cur = db[TOPICS].find(query).sort([(sort, -1 if order == "desc" else 1), ("_id", 1)]).skip((page - 1) * page_size).limit(page_size)
    items = [topic_out(d) for d in await cur.to_list(length=page_size)]
    return {"items": items, "total": total, "page": page, "page_size": page_size,
            "pages": max(1, math.ceil(total / page_size)), "traffic_note": TRAFFIC_NOTE}


async def get_topic(db, tid: str) -> Dict:
    if not ID_RE.match(tid):
        raise HTTPException(404, "Trend not found")
    d = await db[TOPICS].find_one({"_id": tid})
    if not d:
        raise HTTPException(404, "Trend not found")
    return topic_out(d, detail=True)


async def history(db, tid: str, hours: int) -> Dict:
    if not ID_RE.match(tid):
        raise HTTPException(404, "Trend not found")
    d = await db[TOPICS].find_one({"_id": tid})
    if not d:
        raise HTTPException(404, "Trend not found")
    since = utcnow() - timedelta(hours=hours)
    snaps = await db[SNAPSHOTS].find({"topic_id": tid, "observed_at": {"$gte": since}}).sort("observed_at", 1).to_list(length=2000)
    m = compute_metrics(snaps, get_settings().min_observations_for_growth)
    return {"id": tid, "keyword": d["keyword"], "country": d["country"], "hours": hours,
            "first_seen": iso(d.get("first_seen")), "last_seen": iso(d.get("last_seen")),
            "observation_count": d.get("observation_count", 0),
            "metrics": {**m, "min_observations_required": get_settings().min_observations_for_growth},
            "points": [{"observed_at": iso(s["observed_at"]), "approx_traffic": s.get("approx_traffic"),
                        "traffic_label": s.get("traffic_label"), "rank": s.get("rank"), "mentions": s.get("mentions"),
                        "news_count": s.get("news_count"), "source": s["source"]} for s in snaps],
            "traffic_note": TRAFFIC_NOTE}


async def worldwide_top10(db) -> Dict:
    docs = await db[TOPICS].find({"last_seen": {"$gte": _active_cutoff()}}).limit(5000).to_list(length=5000)
    groups: Dict[str, Dict] = {}
    for d in docs:
        g = groups.setdefault(d["normalized_keyword"], {"keyword": d["keyword"], "countries": [], "news": 0})
        g["countries"].append({"country": d["country"], "topic_id": d["_id"], "approx_traffic": d.get("approx_traffic"),
                               "approx_traffic_label": d.get("approx_traffic_label"), "rank": d.get("last_rank")})
        g["news"] += d.get("news_count", 0)
    ranked = sorted(groups.values(), key=lambda g: (-len(g["countries"]),
                                                    -max([c["approx_traffic"] or 0 for c in g["countries"]]), -g["news"], g["keyword"]))
    items = []
    for i, g in enumerate(ranked[:10], start=1):
        g["countries"].sort(key=lambda c: -(c["approx_traffic"] or 0))
        items.append({"position": i, "keyword": g["keyword"], "country_count": len(g["countries"]),
                      "related_news_count": g["news"], "countries": g["countries"]})
    return {"items": items, "window_hours": get_settings().active_window_hours,
            "tracked_countries": len({d["country"] for d in docs}), "methodology": METHODOLOGY,
            "traffic_note": TRAFFIC_NOTE}


async def countries(db) -> Dict:
    cutoff = _active_cutoff()
    agg = await aggregate(db[TOPICS], [
        {"$group": {"_id": "$country", "total": {"$sum": 1}, "last_seen": {"$max": "$last_seen"}}}])
    act = await aggregate(db[TOPICS], [
        {"$match": {"last_seen": {"$gte": cutoff}}},
        {"$group": {"_id": "$country", "active": {"$sum": 1}}}])
    active_by = {a["_id"]: a["active"] for a in act}
    for a in agg:
        a["active"] = active_by.get(a["_id"], 0)
    by = {a["_id"]: a for a in agg}
    items = []
    for c in await db[COUNTRIES].find({}).sort("code", 1).to_list(length=500):
        a = by.get(c["code"], {})
        items.append({"code": c["code"], "name": c.get("name", c["code"]), "enabled": c.get("enabled", True),
                      "active_topics": a.get("active", 0), "total_topics": a.get("total", 0),
                      "last_seen": iso(a.get("last_seen"))})
    return {"items": items}


async def statistics(db) -> Dict:
    cutoff = _active_cutoff()

    async def group(field: str, unwind: bool = False):
        pipe = ([{"$unwind": f"${field}"}] if unwind else []) + [
            {"$group": {"_id": f"${field}", "count": {"$sum": 1}}}, {"$sort": {"count": -1}}]
        return {str(r["_id"]): r["count"] for r in await aggregate(db[TOPICS], pipe)}

    last_run = await db[COLLECTION_LOGS].find({"kind": "run", "status": {"$ne": "running"}}).sort("started_at", -1).limit(1).to_list(length=1)
    return {"total_topics": await db[TOPICS].count_documents({}),
            "active_topics": await db[TOPICS].count_documents({"last_seen": {"$gte": cutoff}}),
            "total_snapshots": await db[SNAPSHOTS].count_documents({}),
            "by_country": await group("country"), "by_category": await group("category"),
            "by_source": await group("sources", unwind=True),
            "active_window_hours": get_settings().active_window_hours,
            "last_collection": ({"run_id": last_run[0]["run_id"], "status": last_run[0]["status"],
                                 "finished_at": iso(last_run[0].get("finished_at"))} if last_run else None)}


def _clean(d: Dict) -> Dict:
    d = {k: iso(v) for k, v in d.items() if k != "_id"}
    return d


async def collection_status(db) -> Dict:
    runs = await db[COLLECTION_LOGS].find({"kind": "run"}).sort("started_at", -1).limit(5).to_list(length=5)
    sources = await db[DATA_SOURCES].find({}).sort("key", 1).to_list(length=100)
    logs = await db[COLLECTION_LOGS].find({"kind": "task"}).sort("started_at", -1).limit(30).to_list(length=30)
    running = any(r["status"] == "running" and aware(r["started_at"]) >= utcnow() - timedelta(minutes=30) for r in runs)
    return {"running": running, "recent_runs": [_clean(r) for r in runs],
            "sources": [_clean({k: v for k, v in s.items() if k in (
                "key", "type", "name", "enabled", "interval_minutes", "last_run_at", "last_success_at", "last_status",
                "last_error", "last_items", "last_duration_ms", "consecutive_failures", "total_runs")}) for s in sources],
            "recent_logs": [_clean(l) for l in logs]}
