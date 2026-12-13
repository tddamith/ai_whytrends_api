"""Social distribution · Overview. One read-only call for the website's /dashboard/distribution: autopilot state, setup progress,
accounts that need attention, 7-day counts, the next posts, recent sends and per-platform totals.

Same access rule as the queue: a key with `distribution:queue` plus the signed-in admin's session in `X-Admin-Session`.
Everything comes from the distribution collections; nothing here calls a platform. Reach, engagement and clicks are not
collected yet, so per-platform rows carry only what BuzzWhy itself knows (accounts, published, failed)."""
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends

from app.core.database import DIST_QUEUE, DIST_RUNS, DIST_SENDS, DIST_SETTINGS, aware, get_db
from app.modules.auth.dependencies import require_scope
from app.modules.distribution import queue
from app.modules.distribution import service as accounts
from app.modules.distribution.providers import PROVIDERS
from app.modules.distribution.router import admin_session

router = APIRouter(prefix="/api/v1/distribution", tags=["distribution"],
                   dependencies=[Depends(require_scope("distribution:queue")), Depends(admin_session)])

WEEK = timedelta(days=7)
UPCOMING = 5
ACTIVITY = 8
FINISHED = ("published", "failed", "missed")
RULE_KEYS = ("per_hour", "gap_minutes", "hours_ahead")


async def _articles_shared(db, since: datetime, until: datetime) -> int:
    """Distinct articles with at least one published send in (since, until]."""
    item_ids = await db[DIST_SENDS].distinct("item_id", {"status": "published", "finished_at": {"$gt": since, "$lte": until}})
    if not item_ids:
        return 0
    items = await db[DIST_QUEUE].find({"_id": {"$in": item_ids}}, {"article.slug": 1}).to_list(length=len(item_ids))
    return len({i["article"]["slug"] for i in items})


async def _upcoming(db, now: datetime, paused: bool) -> List[dict]:
    items = await db[DIST_QUEUE].find({"slot_at": {"$gt": now}, "started": {"$ne": True}}).sort("slot_at", 1).limit(UPCOMING).to_list(length=UPCOMING)
    sends = await db[DIST_SENDS].find({"item_id": {"$in": [i["_id"] for i in items]}}).sort("at", 1).to_list(length=500) if items else []
    by_item: Dict[str, list] = {}
    for s in sends:
        by_item.setdefault(s["item_id"], []).append(queue._send_view(s, paused, now))
    out = []
    for i in items:
        sv = by_item.get(i["_id"], [])
        out.append({"id": i["_id"], "slot_at": aware(i["slot_at"]), "keyword": i["keyword"], "country": i["country"],
                    "country_name": queue.country_name(i["country"]),
                    "article": {"slug": i["article"]["slug"], "headline": i["article"]["headline"], "image_url": i["article"].get("image_url")},
                    "platforms": list(dict.fromkeys(s["platform"] for s in sv)), "state": queue._state(sv, paused)})
    return out


async def _activity(db) -> List[dict]:
    sends = await db[DIST_SENDS].find({"status": {"$in": list(FINISHED)}, "finished_at": {"$ne": None}}).sort("finished_at", -1).limit(ACTIVITY).to_list(length=ACTIVITY)
    items = {i["_id"]: i for i in await db[DIST_QUEUE].find({"_id": {"$in": list({s["item_id"] for s in sends})}}, {"article": 1}).to_list(length=ACTIVITY)} if sends else {}
    out = []
    for s in sends:
        art = (items.get(s["item_id"]) or {}).get("article") or {}
        out.append({"id": s["_id"], "platform": s["platform"], "account_name": s["account_name"], "status": s["status"], "at": aware(s["finished_at"]),
                    "headline": art.get("headline"), "slug": art.get("slug"), "post_url": s.get("post_url"), "error": s.get("error")})
    return out


async def overview_view(db, now: Optional[datetime] = None) -> Dict[str, Any]:
    now = now or queue.utcnow()
    week_ago = now - WEEK
    cfg = await queue.get_config(db)
    saved = await db[DIST_SETTINGS].find_one({"_id": "queue"}) or {}
    acc = await accounts.list_accounts(db)

    attention = [a for a in acc["accounts"] if a["status"] != "connected"]
    affected = 0
    if attention:
        affected = len(await db[DIST_SENDS].distinct("item_id", {"account_id": {"$in": [a["id"] for a in attention]}, "status": "queued", "at": {"$gt": now}}))

    published = await db[DIST_SENDS].count_documents({"status": "published", "finished_at": {"$gte": week_ago}})
    failed = await db[DIST_SENDS].count_documents({"status": "failed", "finished_at": {"$gte": week_ago}})
    missed = await db[DIST_SENDS].count_documents({"status": "missed", "finished_at": {"$gte": week_ago}})
    scheduled = await db[DIST_SENDS].count_documents({"status": "queued", "at": {"$gt": now}})
    nxt = await db[DIST_SENDS].find({"status": "queued", "at": {"$gt": now}}).sort("at", 1).limit(1).to_list(length=1)

    platforms = []
    for key, p in PROVIDERS.items():
        platforms.append({"platform": key, "name": p.name,
                          "accounts": sum(a["platform"] == key and a["status"] != "reconnect_needed" for a in acc["accounts"]),
                          "published_7d": await db[DIST_SENDS].count_documents({"platform": key, "status": "published", "finished_at": {"$gte": week_ago}}),
                          "failed_7d": await db[DIST_SENDS].count_documents({"platform": key, "status": "failed", "finished_at": {"$gte": week_ago}})})

    on = [c for c in queue.country_codes() if queue._is_on(cfg, c)]
    routed = [a for a in acc["accounts"] if queue.workspace_code(a["workspace"]) not in (None, queue.WORLDWIDE)]
    last = await db[DIST_RUNS].find({}).sort([("at", -1), ("seq", -1)]).limit(1).to_list(length=1)

    return {
        "autopilot": {"paused": cfg["paused"], "last_run_at": aware(last[0]["at"]) if last else None,
                      "next_rebuild_at": queue._hour(now) + timedelta(hours=1)},
        "accounts": {"summary": acc["summary"], "queued_affected": affected,
                     "attention": [{"id": a["id"], "platform": a["platform"], "name": a["name"], "status": a["status"],
                                    "expires_in_days": a["expires_in_days"]} for a in attention]},
        "kpis": {"articles_7d": await _articles_shared(db, week_ago, now), "articles_prev_7d": await _articles_shared(db, week_ago - WEEK, week_ago),
                 "scheduled": scheduled, "next_at": aware(nxt[0]["at"]) if nxt else None,
                 "published_7d": published, "failed_7d": failed, "missed_7d": missed,
                 "success_rate": round(published * 100 / (published + failed), 1) if published + failed else None},
        "upcoming": await _upcoming(db, now, cfg["paused"]),
        "activity": await _activity(db),
        "platforms": platforms,
        "setup": {
            "accounts_connected": acc["summary"]["connected"],
            "countries_chosen": bool(saved.get("countries")), "countries_on": [queue.country_name(c) for c in on],
            "routed_accounts": len(routed),
            "rules_saved": any(k in saved for k in RULE_KEYS), "rules": {k: cfg[k] for k in RULE_KEYS},
            "autopilot_on": not cfg["paused"],
        },
    }


@router.get("/overview")
async def overview(db=Depends(get_db)):
    return await overview_view(db)
