"""Social distribution · Article distribution: every published BuzzWhy article with its per-account share state, and the
admin's hand actions on them (Share now, schedule, Exclude, caption Preview).

"The CMS" is the published `seo_articles` collection itself, so the list is always current; `synced_at` is when it was read.
Hand shares reuse the queue's send pipeline (items with source "manual"): autopilot rebuilds never touch them, and they go out
even while the autopilot is paused. An article is never sent twice to the same account: accounts that already have it, or have
it scheduled, are skipped."""
import re
import secrets
from datetime import datetime
from typing import Any, Dict, List, Optional

from app.core.config import get_settings
from app.core.database import DIST_ACCOUNTS, DIST_ARTICLE_FLAGS, DIST_QUEUE, DIST_SENDS, SEO_ARTICLES, aware, utcnow
from app.modules.distribution import queue
from app.modules.distribution import service as accounts
from app.modules.distribution.providers import PROVIDERS, Post

PUBLISHED = {"publication.state": "published", "live": {"$ne": None}}
STATUSES = ["not_shared", "scheduled", "partly_shared", "published", "failed", "excluded"]
PENDING = ("queued", "sending")
MAX_SCAN = 2000


def _info(d: dict) -> dict:
    live, c = d["live"], d["live"]["content"]
    site = get_settings().distribution_site_url.rstrip("/")
    return {"id": d["_id"], "slug": live["slug"], "headline": c["headline"], "excerpt": c.get("excerpt"), "image_url": (c.get("featured_image") or {}).get("url"),
            "country": d.get("geo"), "country_name": queue.country_name(d["geo"]) if d.get("geo") else None, "category": c.get("category"),
            "published_at": aware(live.get("published_at")), "url": f"{site}/news/{live['slug']}" if site else None,
            "keyword": c.get("primary_keyword")}


def _post(info: dict, platform: str) -> Post:
    return Post(info["headline"], queue.article_url(info["slug"], platform), info["image_url"], info.get("keyword"),
                photo=queue.share_card({**info, "source": "article"}) if platform == "facebook" else None)


async def _healthy(db) -> List[dict]:
    rows = await db[DIST_ACCOUNTS].find({}).sort([("platform", 1), ("name", 1)]).to_list(length=500)
    return [r for r in rows if accounts.view(r)["status"] != "reconnect_needed"]


async def _latest_sends(db, article_ids: List[str]) -> Dict[str, Dict[str, dict]]:
    """article id -> account id -> that account's latest send of the article."""
    out: Dict[str, Dict[str, dict]] = {}
    for s in await db[DIST_SENDS].find({"article_id": {"$in": article_ids}}).sort("at", 1).to_list(length=50000):
        out.setdefault(s["article_id"], {})[s["account_id"]] = s
    return out


def _status(latest: Dict[str, dict], excluded: bool, postable: set) -> str:
    """published = every healthy account that can take this article has it; partly_shared = some do."""
    st = [s["status"] for s in latest.values()]
    published, pending, failed = st.count("published"), sum(x in PENDING for x in st), st.count("failed")
    if excluded and not published and not pending:
        return "excluded"
    if published:
        everyone = postable <= {a for a, s in latest.items() if s["status"] == "published"}
        return "published" if everyone and not pending else "partly_shared"
    if pending:
        return "scheduled"
    return "failed" if failed else "not_shared"


def _row(info: dict, latest: Dict[str, dict], excluded: bool, healthy: List[dict]) -> dict:
    taken = {a for a, s in latest.items() if s["status"] in PENDING + ("published",)}
    postable = {a["_id"] for a in healthy if PROVIDERS[a["platform"]].cannot_post(_post(info, a["platform"])) is None}
    return {**info, "excluded": excluded, "status": _status(latest, excluded, postable),
            "accounts": [{"account_id": s["account_id"], "platform": s["platform"], "name": s["account_name"], "status": s["status"],
                          "at": aware(s["at"]), "post_url": s.get("post_url"), "error": s.get("error")} for s in latest.values()],
            "available": 0 if excluded else len(postable - taken)}


async def list_articles(db, country: Optional[str] = None, category: Optional[str] = None, status: Optional[str] = None,
                        q: Optional[str] = None, limit: int = 50, offset: int = 0) -> dict:
    now = utcnow()
    base = dict(PUBLISHED)
    all_docs = await db[SEO_ARTICLES].find(base, {"geo": 1, "live.content.category": 1}).to_list(length=MAX_SCAN)
    filt: Dict[str, Any] = dict(base)
    if country:
        filt["geo"] = country
    if category:
        filt["live.content.category"] = category
    if q:
        filt["live.content.headline"] = {"$regex": re.escape(q.strip()[:100]), "$options": "i"}
    docs = await db[SEO_ARTICLES].find(filt).sort("live.published_at", -1).to_list(length=MAX_SCAN)
    ids = [d["_id"] for d in docs]
    latest = await _latest_sends(db, ids)
    flags = await queue.excluded_ids(db)
    healthy = await _healthy(db)
    rows = [_row(_info(d), latest.get(d["_id"], {}), d["_id"] in flags, healthy) for d in docs]
    counts = {s: sum(r["status"] == s for r in rows) for s in STATUSES}
    if status:
        rows = [r for r in rows if r["status"] == status]
    countries = sorted({d["geo"] for d in all_docs if d.get("geo")})
    return {
        "synced_at": now, "total": len(rows), "limit": limit, "offset": offset, "items": rows[offset: offset + limit],
        "counts": counts, "accounts_available": len(healthy),
        "filters": {"countries": [{"code": c, "name": queue.country_name(c)} for c in countries],
                    "categories": sorted({d["live"]["content"].get("category") for d in all_docs if d["live"]["content"].get("category")}),
                    "statuses": STATUSES},
    }


async def _published(db, article_ids: List[str]) -> Dict[str, dict]:
    return {d["_id"]: d for d in await db[SEO_ARTICLES].find({**PUBLISHED, "_id": {"$in": article_ids}}).to_list(length=len(article_ids))}


async def share(db, article_ids: List[str], account_ids: Optional[List[str]] = None, at: Optional[datetime] = None) -> dict:
    """Share now (at = None or past) or schedule (at in the future). Default accounts: every healthy one."""
    now = utcnow()
    when = max(aware(at), now) if at else now
    docs = await _published(db, article_ids)
    flags = await queue.excluded_ids(db)
    healthy = await _healthy(db)
    targets = [a for a in healthy if account_ids is None or a["_id"] in account_ids]
    unknown = [] if account_ids is None else [a for a in account_ids if a not in {h["_id"] for h in healthy}]
    latest = await _latest_sends(db, list(docs))
    results, item_ids = [], []
    for aid in article_ids:
        d = docs.get(aid)
        if d is None:
            results.append({"article_id": aid, "status": "not_found", "queued": [], "skipped": []})
            continue
        if aid in flags:
            results.append({"article_id": aid, "status": "excluded", "queued": [], "skipped": []})
            continue
        info, sends, skipped = _info(d), [], [{"account_id": a, "reason": "Account not found or needs reconnecting."} for a in unknown]
        item_id = secrets.token_hex(8)
        for a in targets:
            prev = latest.get(aid, {}).get(a["_id"])
            if prev and prev["status"] in PENDING + ("published",):
                skipped.append({"account_id": a["_id"], "platform": a["platform"], "name": a["name"],
                                "reason": "Already shared to this account." if prev["status"] == "published" else "Already scheduled for this account."})
                continue
            post = _post(info, a["platform"])
            why = PROVIDERS[a["platform"]].cannot_post(post)
            if why:
                skipped.append({"account_id": a["_id"], "platform": a["platform"], "name": a["name"], "reason": why})
                continue
            sends.append({"_id": secrets.token_hex(8), "item_id": item_id, "article_id": aid, "account_id": a["_id"], "platform": a["platform"],
                          "account_name": a["name"], "at": when, "status": "queued", "url": post.url, "source": "manual"})
        if sends:
            await db[DIST_QUEUE].insert_one({"_id": item_id, "source": "manual", "slot_at": when, "keyword_id": None, "keyword": None,
                                             "article": {"id": aid, "slug": info["slug"], "headline": info["headline"], "image_url": info["image_url"]},
                                             "started": False, "created_at": now})
            await db[DIST_SENDS].insert_many(sends)
            item_ids.append(item_id)
        results.append({"article_id": aid, "status": "queued" if sends else "nothing_to_send", "queued": [s["_id"] for s in sends], "skipped": skipped})
    sent = None
    if item_ids and when <= now:   # Share now: post straight away instead of waiting for the scheduler tick
        sent = await queue.send_due(db, now, limit=500, extra={"item_id": {"$in": item_ids}})
    outcome = {s["_id"]: s for s in await db[DIST_SENDS].find({"item_id": {"$in": item_ids}}).to_list(length=5000)}
    for r in results:
        r["queued"] = [{"account_id": outcome[i]["account_id"], "platform": outcome[i]["platform"], "name": outcome[i]["account_name"],
                        "status": outcome[i]["status"], "at": aware(outcome[i]["at"]), "post_url": outcome[i].get("post_url"),
                        "error": outcome[i].get("error")} for i in r["queued"]]
    return {"scheduled_for": None if sent is not None else when, "sent": sent, "results": results}


async def set_excluded(db, article_ids: List[str], excluded: bool) -> dict:
    """Excluded articles are never shared (autopilot or Share now). Excluding also cancels sends that have not started."""
    found = list(await _published(db, article_ids))
    now = utcnow()
    for aid in found:
        await db[DIST_ARTICLE_FLAGS].update_one({"_id": aid}, {"$set": {"excluded": excluded, "updated_at": now}}, upsert=True)
    cancelled = 0
    if excluded and found:
        res = await db[DIST_SENDS].update_many({"article_id": {"$in": found}, "status": "queued"},
                                               {"$set": {"status": "cancelled", "error": "Article excluded from distribution.", "finished_at": now}})
        cancelled = res.modified_count
    return {"updated": found, "not_found": [a for a in article_ids if a not in found], "cancelled": cancelled}


async def preview(db, article_id: str) -> Optional[dict]:
    """The exact text each account would post, with the platform's limit, and whether it can be sent there."""
    d = (await _published(db, [article_id])).get(article_id)
    if d is None:
        return None
    info = _info(d)
    latest = (await _latest_sends(db, [article_id])).get(article_id, {})
    excluded = article_id in await queue.excluded_ids(db)
    out = []
    for a in await db[DIST_ACCOUNTS].find({}).sort([("platform", 1), ("name", 1)]).to_list(length=500):
        p, post = PROVIDERS[a["platform"]], _post(info, a["platform"])
        text = p.text(post)
        prev = latest.get(a["_id"])
        health = accounts.view(a)["status"]
        reason = ("Article excluded from distribution." if excluded else
                  "Account needs reconnecting." if health == "reconnect_needed" else
                  p.cannot_post(post) or
                  ("Already shared to this account." if prev and prev["status"] == "published" else
                   "Already scheduled for this account." if prev and prev["status"] in PENDING else None))
        out.append({"account_id": a["_id"], "platform": a["platform"], "name": a["name"], "text": text, "length": len(text), "limit": p.limit,
                    "link": post.url, "link_attached": p.attaches_link(post), "image_url": info["image_url"], "can_send": reason is None, "reason": reason})
    return {"article": {**info, "excluded": excluded}, "previews": out}
