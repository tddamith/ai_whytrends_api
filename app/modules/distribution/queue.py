"""Social distribution · Publishing queue (Autopilot).

Every hour (and on "Rebuild now") the queue is rebuilt from the active trend keywords:
  score keywords (volume, growth, freshness, coverage) -> keep those with a published BuzzWhy article, a country that is on,
  a healthy account and a score over the threshold -> fill PER_HOUR slots an hour, GAP minutes apart, HOURS_AHEAD hours ahead.
Slots already due or already sending are locked and never re-ranked. The publisher (scheduler tick) sends due posts while the
autopilot is on; while it is paused, due posts are "held" and the queue keeps rebuilding.

Keyword volume is the Google Trends traffic bucket ("20K+"), not a Google Ads search volume. Growth comes from the collector's
traffic history and is coarse; keywords without enough history score a neutral 50 for growth."""
import logging
import math
import re
import secrets
import time
import unicodedata
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode

from pymongo import ReturnDocument

from app.core.config import get_settings
from app.core.database import (DIST_ACCOUNTS, DIST_ARTICLE_FLAGS, DIST_CREATIONS, DIST_QUEUE, DIST_RUNS, DIST_SENDS, DIST_SETTINGS, DIST_SKIPS, RESEARCH_REPORTS, SCHEDULER_STATE,
                               HEADLINES, SEO_ARTICLES, TOPICS, TREND_KEYWORDS, aware, utcnow)
from app.core.redis import acquire_lock, release_lock
from app.modules.collector.countries import COUNTRIES
from app.modules.distribution import creator, crypto
from app.modules.distribution import service as accounts
from app.modules.distribution.providers import PROVIDERS, NotReadable, PlatformError, Post, Revoked

log = logging.getLogger(__name__)
WORLDWIDE = "WW"
PLATFORM_ORDER = list(PROVIDERS)
SEND_STAGGER = timedelta(minutes=5)          # the 2nd account of a slot posts 5 minutes after the 1st, and so on
DUPLICATE_WINDOW = timedelta(hours=24)
READ_RETRY, READ_TRIES = timedelta(minutes=5), 3   # Facebook couldn't read the page: try again this much later, this often
STUCK_AFTER = timedelta(minutes=10)        # a send still "sending" after this was interrupted (restart, crash)
SCHEDULER_LATE = timedelta(minutes=3)      # no autopilot tick for this long: the page says the scheduler isn't running
MISSED_AFTER = timedelta(hours=2)          # a held post older than this is dropped on resume, not posted late
DEFAULTS: Dict[str, Any] = {
    "paused": True,                          # nothing is published until the admin presses Resume
    "countries": {},                         # code -> on/off; a missing code counts as on
    "weights": {"volume": 40, "growth": 30, "freshness": 20, "coverage": 10},
    "threshold": 50, "per_hour": 3, "gap_minutes": 20, "hours_ahead": 3,
    "pinned": [],                            # keyword ids placed first until they go out
    # "trending": each country's current Google Trends list (the website's "N trending searches" per country), top `top_n`,
    # in the same order (traffic, then newest), each posted with its top story. "keywords": the scored SEO keyword list.
    # Default comes from DISTRIBUTION_QUEUE_SOURCE (get_config); saving it in the rules overrides that.
    "source": None, "top_n": 10,
    "max_per_day": 0,                        # stories posted per calendar day (DISTRIBUTION_DAY_ZONE); 0 = no limit
}
FRESH_BATCH = timedelta(minutes=10)          # topics seen within this of a country's newest one form its current list
STALE_AFTER = timedelta(hours=3)             # a country whose list is older than this (collector stopped) is left out
ALIASES = {"usa": "US", "united states of america": "US", "uk": "GB", "britain": "GB", "great britain": "GB", "england": "GB"}


# ------------------------------------------------------------------ settings

async def get_config(db) -> Dict[str, Any]:
    row = await db[DIST_SETTINGS].find_one({"_id": "queue"}) or {}
    cfg = {**DEFAULTS, **{k: v for k, v in row.items() if k != "_id"}}
    cfg["weights"] = {**DEFAULTS["weights"], **(row.get("weights") or {})}
    if cfg.get("source") not in ("trending", "keywords"):
        cfg["source"] = "trending" if get_settings().distribution_queue_source == "trending" else "keywords"
    return cfg


async def _set(db, fields: Dict[str, Any]) -> None:
    await db[DIST_SETTINGS].update_one({"_id": "queue"}, {"$set": fields}, upsert=True)


def country_codes() -> List[str]:
    s = get_settings()
    return list(dict.fromkeys([*s.default_countries, *s.extra_countries])) + [WORLDWIDE]


def country_name(code: str) -> str:
    return "Worldwide" if code == WORLDWIDE else (COUNTRIES.get(code) or {}).get("name") or code


def workspace_code(workspace: str) -> Optional[str]:
    """Accounts are tied to countries by their workspace label: "Worldwide", a code ("LK") or a name ("Sri Lanka", "USA")."""
    w = (workspace or "").strip()
    low = w.lower()
    if low in ("", "worldwide", "global", "all", "ww"):
        return WORLDWIDE
    if low in ALIASES:
        return ALIASES[low]
    if w.upper() in COUNTRIES:
        return w.upper()
    return next((c for c, v in COUNTRIES.items() if (v.get("name") or "").lower() == low), None)


def _is_on(cfg, code: str) -> bool:
    return bool(cfg["countries"].get(code, True))


# ------------------------------------------------------------------ scoring

def _clamp(v: float) -> int:
    return int(max(0, min(100, round(v))))


def score_parts(kw: dict, growth_pct: Optional[float], now: datetime) -> Dict[str, int]:
    traffic = kw.get("max_traffic") or 0
    age_h = max(0.0, (now - (aware(kw.get("first_seen")) or now)).total_seconds() / 3600)
    return {
        "volume": _clamp(20 * math.log10(traffic)) if traffic > 0 else 0,        # 1K+ = 60, 10K+ = 80, 100K+ = 100
        "growth": 50 if growth_pct is None else _clamp(50 + growth_pct / 20),      # +1,000% = 100, flat = 50
        "freshness": 100 if age_h <= 2 else _clamp(100 - (age_h - 2) * 100 / 22),  # 0 after a day
        "coverage": _clamp(40 + 20 * (kw.get("headline_count") or 0)),              # how clearly the news explains it
    }


def total(parts: Dict[str, int], weights: Dict[str, int]) -> int:
    w = sum(weights.values()) or 1
    return round(sum(parts[k] * weights.get(k, 0) for k in parts) / w)


# ------------------------------------------------------------------ building

def _hour(t: datetime) -> datetime:
    return t.replace(minute=0, second=0, microsecond=0)


def _locked_q(now: datetime) -> dict:
    return {"$or": [{"slot_at": {"$lte": now}}, {"started": True}]}


async def _articles_for(db, keywords: List[dict], cfg: Optional[Dict[str, Any]] = None) -> Dict[str, dict]:
    """keyword id -> newest published article whose research came from one of the keyword's topics (or whose primary keyword matches)."""
    topic_ids = list({t for k in keywords for t in k.get("topic_ids", [])})
    reports = await db[RESEARCH_REPORTS].find({"trend_id": {"$in": topic_ids}}, {"trend_id": 1}).to_list(length=20000) if topic_ids else []
    by_report = {r["_id"]: r["trend_id"] for r in reports}
    excluded = await excluded_ids(db)
    arts = await db[SEO_ARTICLES].find({"_id": {"$nin": list(excluded)}, "publication.state": "published", "live": {"$ne": None}, "$or": [
        {"research_id": {"$in": list(by_report)}}, {"live.content.primary_keyword": {"$in": [k["keyword"] for k in keywords]}}]},
        {"research_id": 1, "live": 1}).to_list(length=20000)
    arts.sort(key=lambda a: aware(a["live"].get("published_at")) or datetime.min.replace(tzinfo=utcnow().tzinfo), reverse=True)
    out: Dict[str, dict] = {}
    for k in keywords:
        tids = set(k.get("topic_ids", []))
        for a in arts:
            if by_report.get(a.get("research_id")) in tids or (a["live"]["content"].get("primary_keyword") or "").lower() == k["keyword"].lower():
                c = a["live"]["content"]
                out[k["_id"]] = {"id": a["_id"], "slug": a["live"]["slug"], "headline": c["headline"],
                                 "image_url": (c.get("featured_image") or {}).get("url"), "source": "article"}
                break
    # No written BuzzWhy article: use the keyword's trending story, the same "Top stories" the website shows at /news/{title}-{id}.
    missing = [k for k in keywords if k["_id"] not in out]
    tids = list({t for k in missing for t in k.get("topic_ids", [])})
    heads = await db[HEADLINES].find({"topic_id": {"$in": tids}, "_id": {"$nin": list(excluded)}},
                                     {"title": 1, "image": 1, "topic_id": 1, "last_seen": 1, "country": 1, "countries": 1}).to_list(length=50000) if tids else []
    by_topic: Dict[str, List[dict]] = {}
    for h in heads:
        by_topic.setdefault(h["topic_id"], []).append(h)
    for k in missing:
        hs = [h for t in k.get("topic_ids", []) for h in by_topic.get(t, []) if usable_title(h.get("title"))]
        if not hs:
            continue
        # A keyword trends in several countries: take a story from a country that is turned on, in the keyword's own order
        # (so USA gets a US story, not another country's), then one with a picture (Instagram needs it), then the newest.
        wanted = [c for c in k.get("countries", []) if cfg is None or _is_on(cfg, c)]
        rank = {c: i for i, c in enumerate(wanted)}

        def order(x, rank=rank):
            seen_in = [rank[c] for c in (x.get("countries") or [x.get("country")]) if c in rank]
            return (-(min(seen_in) if seen_in else len(rank) + 1), bool(x.get("image")),
                    aware(x.get("last_seen")) or datetime.min.replace(tzinfo=utcnow().tzinfo))
        h = max(hs, key=order)
        out[k["_id"]] = {"id": h["_id"], "slug": headline_slug(h["_id"], h["title"]), "headline": h["title"], "image_url": h.get("image"), "source": "headline"}
    return out


def _day_zone():
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    try:
        return ZoneInfo(get_settings().distribution_day_zone)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def day_of(t: datetime):
    return t.astimezone(_day_zone()).date()


def day_bounds(t: datetime):
    """UTC start and end of the calendar day (in the day zone) that contains t."""
    z = _day_zone()
    local = t.astimezone(z)
    first = datetime(local.year, local.month, local.day, tzinfo=z)
    return first.astimezone(t.tzinfo), (first + timedelta(days=1)).astimezone(t.tzinfo)


async def posts_per_day(db, since: datetime, until: datetime) -> Dict[Any, int]:
    """Stories counted against the daily limit, per day: queue items with a send that is out or still going out, plus previews.
    One story is one post however many accounts it goes to; failed and missed ones don't count."""
    live = await db[DIST_SENDS].distinct("item_id", {"status": {"$in": ["queued", "sending", "published"]}, "at": {"$gte": since - timedelta(hours=6), "$lt": until}})
    items = await db[DIST_QUEUE].find({"slot_at": {"$gte": since, "$lt": until}, "$or": [{"_id": {"$in": live}}, {"preview": True}]},
                                      {"slot_at": 1}).to_list(length=5000)
    out: Dict[Any, int] = {}
    for i in items:
        d = day_of(aware(i["slot_at"]))
        out[d] = out.get(d, 0) + 1
    return out


async def _trending_now(db, cfg: Dict[str, Any], now: datetime):
    """Each turned-on country's current trending searches, top `top_n`, as keyword-like rows plus their story (the first news
    item, i.e. the one the website leads with) and growth. Story ids are the collector's headline ids, so the post links to the
    same /news/{title}-{id} page the website's country list links to."""
    from app.modules.collector.ingest import headline_id
    excluded = await excluded_ids(db)
    rows: List[dict] = []
    arts: Dict[str, dict] = {}
    growth: Dict[str, Optional[float]] = {}
    for code in country_codes():
        if code == WORLDWIDE or not _is_on(cfg, code):
            continue
        newest = await db[TOPICS].find_one({"country": code}, {"last_seen": 1}, sort=[("last_seen", -1)])
        seen = aware((newest or {}).get("last_seen"))
        if seen is None or seen < now - STALE_AFTER:
            continue
        topics = await db[TOPICS].find({"country": code, "last_seen": {"$gte": seen - FRESH_BATCH}}) \
            .sort([("approx_traffic", -1), ("published_at", -1)]).limit(cfg["top_n"]).to_list(length=cfg["top_n"])
        for rank, t in enumerate(topics, 1):
            news = [n for n in t.get("news") or [] if usable_title(n.get("title")) and str(n.get("url", "")).startswith(("http://", "https://"))]
            traffic = t.get("approx_traffic") or 0
            row = {"_id": t["_id"], "keyword": t["keyword"], "countries": [code], "topic_ids": [t["_id"]], "max_traffic": traffic,
                   "traffic_label": t.get("approx_traffic_label") or (f"{traffic:,}+" if traffic else None), "trend_rank": rank,
                   "first_seen": t.get("published_at") or t.get("first_seen"), "headline_count": t.get("news_count") or len(news)}
            rows.append(row)
            growth[t["_id"]] = t.get("growth_pct")
            story = next((n for n in news if headline_id(n["url"]) not in excluded), None)
            if story:
                hid = headline_id(story["url"])
                arts[t["_id"]] = {"id": hid, "slug": headline_slug(hid, story["title"]), "headline": story["title"],
                                  "image_url": story.get("image") or (t.get("image") if story is news[0] else None), "source": "headline"}
    return rows, arts, growth


# A title that is only a section label ("Latest News", "Home | Site"): a listing page picked up as a story, never worth posting.
_SECTION_TITLE = re.compile(r"(the )?(latest|breaking|top|local|more|all|today['’]?s)?\s*(news|headlines|stories|updates|videos|home|homepage)(\s*\|.*)?", re.I)


def usable_title(title: Optional[str]) -> bool:
    title = (title or "").strip()
    return bool(title) and not _SECTION_TITLE.fullmatch(title)


def headline_slug(hid: str, title: str) -> str:
    """The website's /news/{slug} for a collector headline (src/lib/news-link.ts articleSlug): kebab title, max 70 chars, then the 24-hex id."""
    base = re.sub(r"[\u0300-\u036f]", "", unicodedata.normalize("NFKD", title or "")).lower()
    base = re.sub(r"[^a-z0-9]+", "-", base).strip("-")[:70].rstrip("-")
    return f"{base}-{hid}" if base else hid


async def excluded_ids(db) -> set:
    return {d["_id"] for d in await db[DIST_ARTICLE_FLAGS].find({"excluded": True}, {"_id": 1}).to_list(length=20000)}


def article_url(slug: str, platform: str) -> str:
    base = get_settings().distribution_site_url.rstrip("/")
    return f"{base}/news/{slug}?" + urlencode({"utm_source": platform, "utm_medium": "social", "utm_campaign": "autopilot"})


async def _healthy_accounts(db) -> List[dict]:
    rows = await db[DIST_ACCOUNTS].find({}).to_list(length=500)
    return [r for r in rows if accounts.view(r)["status"] != "reconnect_needed"]


def _targets(kw_codes: List[str], cfg, accts: List[dict]) -> List[dict]:
    wanted = {c for c in kw_codes if _is_on(cfg, c)}
    if _is_on(cfg, WORLDWIDE):
        wanted.add(WORLDWIDE)
    picked = [a for a in accts if workspace_code(a.get("workspace", "")) in wanted]
    return sorted(picked, key=lambda a: (PLATFORM_ORDER.index(a["platform"]), a["name"]))


async def rebuild(db, trigger: str = "manual", now: Optional[datetime] = None) -> dict:
    now = now or utcnow()
    cfg = await get_config(db)
    start = _hour(now)
    window_end = start + timedelta(hours=cfg["hours_ahead"])

    # 1. drop every slot that has not started yet; locked ones stay where they are
    future = await db[DIST_QUEUE].find({"slot_at": {"$gt": now}, "started": {"$ne": True}, "source": {"$ne": "manual"}},
                                       {"_id": 1, "moved": 1, "countries": 1}).to_list(length=1000)
    stale = [d["_id"] for d in future if not d.get("moved") or not any(_is_on(cfg, c) for c in d.get("countries") or [])]
    if stale:
        await db[DIST_SENDS].delete_many({"item_id": {"$in": stale}})
        await db[DIST_QUEUE].delete_many({"_id": {"$in": stale}})
    recent = await db[DIST_QUEUE].find({"slot_at": {"$gte": now - DUPLICATE_WINDOW}}).to_list(length=5000)
    taken_slots = {aware(d["slot_at"]) for d in recent if d.get("source") != "manual"}
    # duplicates = posts that went out or are still going out (failed, missed and cancelled sends do not count)
    live = await db[DIST_SENDS].find({"at": {"$gte": now - DUPLICATE_WINDOW}, "status": {"$in": ["queued", "sending", "published"]}},
                                     {"item_id": 1, "article_id": 1}).to_list(length=20000)
    live_items = {x["item_id"] for x in live}
    used_kw = {d["keyword_id"] for d in recent if d["_id"] in live_items and d.get("keyword_id")}
    used_articles = {x.get("article_id") for x in live} | {d["article"]["id"] for d in recent if d["_id"] in live_items and d["article"].get("id")}
    skips = {d["keyword_id"]: aware(d["until"]) for d in await db[DIST_SKIPS].find({"until": {"$gt": now}}).to_list(length=1000)}

    # 2. score every active keyword and decide
    trending = cfg.get("source") == "trending"
    if trending:
        kws, arts, growth = await _trending_now(db, cfg, now)
    else:
        kws = await db[TREND_KEYWORDS].find({"active": True}).sort("rank_score", -1).limit(500).to_list(length=500)
        growth = {}
        tids = list({t for k in kws for t in k.get("topic_ids", [])})
        for t in await db[TOPICS].find({"_id": {"$in": tids}}, {"growth_pct": 1}).to_list(length=20000) if tids else []:
            growth[t["_id"]] = t.get("growth_pct")
        arts = await _articles_for(db, kws, cfg)
    accts = await _healthy_accounts(db)
    pinned = set(cfg["pinned"])
    candidates, skipped, rising = [], [], []
    for k in kws:
        g = [growth[t] for t in k.get("topic_ids", []) if growth.get(t) is not None]
        parts = score_parts(k, max(g) if g else None, now)
        score = total(parts, cfg["weights"])
        codes = [c for c in k.get("countries", []) if c in COUNTRIES]
        on = [c for c in codes if _is_on(cfg, c)]
        art = arts.get(k["_id"])
        row = {"keyword_id": k["_id"], "keyword": k["keyword"], "score": score}
        if not on:
            reason = f"{', '.join(country_name(c) for c in codes) or 'Its country'} is turned off, so this keyword isn’t posted."
        elif art is None:
            reason = "No news story for this search yet." if trending else "No matching published story yet."
        elif k["_id"] in used_kw or art["id"] in used_articles:
            reason = "Already shared in the last 24 hours. Duplicate blocked."
        elif k["_id"] in skips:
            reason = f"Skipped by you until {skips[k['_id']]:%H:%M} UTC."
        elif accts and not _targets(on, cfg, accts):
            reason = f"No healthy connected account for {', '.join(country_name(c) for c in on)} or Worldwide."
            if not _is_on(cfg, WORLDWIDE) and any(workspace_code(a.get("workspace", "")) == WORLDWIDE for a in accts):
                reason += " Your Worldwide accounts post only while Worldwide is on."
        elif not trending and score < cfg["threshold"] and k["_id"] not in pinned:   # the top N list is the filter in trending mode
            reason = f"Below the score threshold of {cfg['threshold']} (scored {score})."
            if score >= cfg["threshold"] - 15:
                rising.append({**row, "country": country_name(on[0])})
        else:
            candidates.append({**row, "parts": parts, "codes": on, "article": art, "pinned": k["_id"] in pinned, "trend_rank": k.get("trend_rank"),
                               "traffic_label": k.get("traffic_label"), "growth_pct": max(g) if g else None})
            continue
        skipped.append({**row, "reason": reason})
    # trending: the country lists' own order (#1 of each country first); keywords: highest score first
    candidates.sort(key=lambda c: (not c["pinned"], c["trend_rank"] or 0, -c["score"]) if trending else (not c["pinned"], -c["score"]))

    # 3. fill the free slots, earliest first
    # Each hour gets `per_hour` slots, `gap_minutes` apart, and never spills into the next hour (two posts can't share a time).
    per_hour = max(1, min(cfg["per_hour"], 60 // cfg["gap_minutes"]))
    slots = [start + timedelta(hours=h, minutes=i * cfg["gap_minutes"]) for h in range(cfg["hours_ahead"]) for i in range(per_hour)]
    free = [s for s in slots if s > now and s not in taken_slots and s < window_end]
    # Maximum posts per day: a slot on a day that is already full stays empty (posts sent earlier that day count too).
    cap = cfg.get("max_per_day") or 0
    if cap and free:
        counts = await posts_per_day(db, day_bounds(free[0])[0], day_bounds(free[-1])[1])
        allowed = []
        for s in free:
            d = day_of(s)
            if counts.get(d, 0) < cap:
                counts[d] = counts.get(d, 0) + 1
                allowed.append(s)
        full = len(free) - len(allowed)
        free = allowed
        for c in candidates[len(free):len(free) + full]:     # the stories those slots would have carried
            skipped.append({"keyword_id": c["keyword_id"], "keyword": c["keyword"], "score": c["score"],
                            "reason": f"Daily limit reached: at most {cap} {'post' if cap == 1 else 'posts'} a day."})
    queued = 0
    run_id = secrets.token_hex(8)
    for slot_at, c in zip(free, candidates):
        item_id = secrets.token_hex(8)
        sends, not_sent = [], []
        for j, a in enumerate(_targets(c["codes"], cfg, accts)):
            post = Post(c["article"]["headline"], article_url(c["article"]["slug"], a["platform"]), c["article"]["image_url"], c["keyword"])
            why = PROVIDERS[a["platform"]].cannot_post(post)
            if why:
                not_sent.append({"account_id": a["_id"], "platform": a["platform"], "account_name": a["name"], "reason": why})
                continue
            sends.append({"_id": secrets.token_hex(8), "item_id": item_id, "account_id": a["_id"], "platform": a["platform"], "account_name": a["name"],
                          "at": slot_at + SEND_STAGGER * len(sends), "status": "queued", "url": post.url,
                          "article_id": c["article"]["id"], "source": "autopilot"})
        preview = not accts                      # nothing connected yet: show what would go out, send nothing
        if not sends and not preview:
            skipped.append({"keyword_id": c["keyword_id"], "keyword": c["keyword"], "score": c["score"],
                            "reason": "; ".join(n["reason"] for n in not_sent) or "No account can take this post."})
            continue
        await db[DIST_QUEUE].insert_one({"_id": item_id, "source": "autopilot", "slot_at": slot_at, "keyword_id": c["keyword_id"], "keyword": c["keyword"],
                                         "country": c["codes"][0], "countries": c["codes"], "traffic_label": c["traffic_label"], "growth_pct": c["growth_pct"],
                                         "score": c["score"], "parts": c["parts"], "pinned": c["pinned"], "article": c["article"], "not_sent": not_sent,
                                         "preview": preview, "started": False, "run_id": run_id, "created_at": now})
        if sends:
            await db[DIST_SENDS].insert_many(sends)
        queued += 1
    skipped.sort(key=lambda s: -s["score"])
    rising.sort(key=lambda s: -s["score"])
    run = {"_id": run_id, "at": now, "seq": time.time_ns(), "trigger": trigger, "scored": len(kws), "queued": queued, "kept": len(taken_slots & set(slots)),
           "skipped": skipped[:30], "skipped_total": len(skipped), "rising": rising[:5]}
    await db[DIST_RUNS].insert_one(run)
    await db[SCHEDULER_STATE].update_one({"_id": "distribution_queue"}, {"$set": {"last_build_hour": start, "last_run_at": now}}, upsert=True)
    return run


# ------------------------------------------------------------------ publishing

async def publish_due(db, now: Optional[datetime] = None, limit: int = 20) -> Dict[str, int]:
    """Sends due posts, oldest first. Each send is claimed atomically (queued -> sending), so two workers never post it twice."""
    now = now or utcnow()
    await close_stuck(db, now)
    paused = (await get_config(db))["paused"]
    if paused:   # pausing the autopilot holds its posts; shares the admin asked for by hand still go out
        held = await db[DIST_SENDS].count_documents({"status": "queued", "at": {"$lte": now}, "source": {"$ne": "manual"}})
        res = await send_due(db, now, limit, {"source": "manual"})
        return {**res, "held": held}
    # held while paused for so long that the trend has likely moved on: never post it late
    missed = await db[DIST_SENDS].update_many({"status": "queued", "at": {"$lt": now - MISSED_AFTER}, "source": {"$ne": "manual"}},
                                              {"$set": {"status": "missed", "error": "Missed its slot while the autopilot was paused.", "finished_at": now}})
    return {**(await send_due(db, now, limit)), "held": 0, "missed": missed.modified_count}


async def close_stuck(db, now: datetime) -> int:
    """Sends left "sending" (the API restarted or crashed mid-post). Never retried by itself: the post may have gone out."""
    res = await db[DIST_SENDS].update_many(
        {"status": "sending", "started_at": {"$lt": now - STUCK_AFTER}},
        {"$set": {"status": "failed", "finished_at": now,
                  "error": "Interrupted while posting (the API restarted or timed out). Check the page on the platform before pressing Retry."}})
    return res.modified_count


async def send_due(db, now: datetime, limit: int = 20, extra: Optional[dict] = None) -> Dict[str, int]:
    done = {"published": 0, "failed": 0}
    for _ in range(limit):
        send = await db[DIST_SENDS].find_one_and_update({"status": "queued", "at": {"$lte": now}, **(extra or {})}, {"$set": {"status": "sending", "started_at": now}},
                                                        sort=[("at", 1)], return_document=ReturnDocument.AFTER)
        if send is None:
            break
        await db[DIST_QUEUE].update_one({"_id": send["item_id"]}, {"$set": {"started": True}})
        result = await _send_one(db, send)
        later = result["status"] == "queued"          # not readable yet: back in the queue for a later try, not finished
        await db[DIST_SENDS].update_one({"_id": send["_id"]}, {"$set": result if later else {**result, "finished_at": utcnow()}})
        done[result["status"]] = done.get(result["status"], 0) + 1
        if result["status"] == "published":   # a pin ends once the keyword has gone out
            await db[DIST_SETTINGS].update_one({"_id": "queue"}, {"$pull": {"pinned": (await db[DIST_QUEUE].find_one({"_id": send["item_id"]}) or {}).get("keyword_id")}})
    return done


async def publish_now(db, item_id: str, key: str, now: Optional[datetime] = None, use_creation: bool = False,
                      platforms: Optional[List[str]] = None) -> Optional[str]:
    """Sends one queue item right away, ahead of its slot ("Post now"), or sends its failed / missed posts again ("Retry").
    Other items keep their slots: only this item's sends move. Returns None (unknown item), "no_account" (preview, nothing to send),
    "nothing" (already out or going out), "repeat" (this idempotency key was already used for this item) or "sent".
    Two guards against double posting: the key, stored atomically on the item, and the per-send claim in send_due."""
    now = now or utcnow()
    item = await db[DIST_QUEUE].find_one({"_id": item_id}, {"_id": 1, "publish_now_key": 1})
    if item is None:
        return None
    if item.get("publish_now_key") == key:      # the same request again (double click, network retry): answer, don't act
        return "repeat"
    only = {} if platforms is None else {"platform": {"$in": platforms}}    # sends left out keep their slot and the queue's post
    sends = await db[DIST_SENDS].find({"item_id": item_id, **only}, {"status": 1}).to_list(length=100)
    if not sends:
        return "no_account"
    if not any(s["status"] in ("queued", "failed", "missed") for s in sends):
        return "nothing"
    claimed = await db[DIST_QUEUE].update_one({"_id": item_id, "publish_now_key": {"$ne": key}}, {"$set": {"publish_now_key": key, "publish_now_at": now}})
    if claimed.modified_count == 0:
        return "repeat"
    if use_creation:     # marked per send, so a later Retry posts the same thing again
        await db[DIST_SENDS].update_many({"item_id": item_id, "status": {"$in": ["queued", "failed", "missed"]}, **only}, {"$set": {"creation": True}})
    await db[DIST_SENDS].update_many({"item_id": item_id, "status": {"$in": ["failed", "missed"]}, **only},
                                     {"$set": {"status": "queued", "error": None, "retried_at": now}, "$unset": {"finished_at": ""}})
    await db[DIST_SENDS].update_many({"item_id": item_id, "status": "queued", **only}, {"$set": {"at": now}})
    await send_due(db, now, limit=len(sends), extra={"item_id": item_id, **only})
    return "sent"


async def _send_one(db, send: dict) -> dict:
    item = await db[DIST_QUEUE].find_one({"_id": send["item_id"]})
    acct = await db[DIST_ACCOUNTS].find_one({"_id": send["account_id"]})
    if item is None or acct is None:
        return {"status": "failed", "error": "The account was disconnected before this post went out."}
    if accounts.view(acct)["status"] == "reconnect_needed":
        return {"status": "failed", "error": "The account needs reconnecting."}
    art = item["article"]
    try:
        token = await accounts.fresh_token(db, acct)
        cfg = await creator.publish_settings(db)
        auto = cfg["auto"] and send.get("source") != "manual" and acct["platform"] in cfg["platforms"]
        creation = await db[DIST_CREATIONS].find_one({"_id": art["id"]}) if (auto or send.get("creation")) else None
        if send.get("creation") or (auto and (creation or {}).get("updated_at")):     # Post creation: "Post now", or automatic publishing
            post = creator.post_for(item, creation, acct["platform"], send["url"], cfg["format"], cfg["template"])
        else:                            # the publishing queue's own post (also when automatic writing has nothing for this story)
            post = Post(art["headline"], send["url"], art.get("image_url"), item.get("keyword"))
        res = await PROVIDERS[acct["platform"]].publish(token, acct, post)
        return {"status": "published", "post_id": res.post_id, "post_url": res.post_url, "error": None}
    except (Revoked, crypto.TokenKeyError) as e:
        await accounts.mark_revoked(db, acct["_id"], str(e))
        return {"status": "failed", "error": f"Access was withdrawn: {e}"[:300]}
    except NotReadable as e:
        tries = (send.get("read_tries") or 0) + 1
        if tries < READ_TRIES:
            return {"status": "queued", "at": utcnow() + READ_RETRY, "read_tries": tries, "error": f"{e} Trying again in 5 minutes."[:300]}
        return {"status": "failed", "read_tries": tries, "error": f"{e} Tried {tries} times; check that the site is up, then Retry."[:300]}
    except PlatformError as e:
        return {"status": "failed", "error": str(e)[:300]}
    except Exception as e:  # noqa: BLE001 -- any other error must still end the send, or it shows "sending" forever
        log.exception("distribution send %s failed", send["_id"])
        return {"status": "failed", "error": f"Unexpected error while posting ({type(e).__name__}). Retry, or check the API log."[:300]}


async def scheduler_running(db, now: datetime) -> bool:
    """False when no autopilot tick happened lately: nothing posts (ENABLE_SCHEDULER off and no `python -m app.worker`)."""
    beat = await db[SCHEDULER_STATE].find_one({"_id": "distribution_tick"})
    return bool(beat and aware(beat["at"]) >= now - SCHEDULER_LATE)


async def run_autopilot(db) -> Optional[dict]:
    """Scheduler tick: rebuild once per hour, then publish what is due. Several workers are fine (Redis lock)."""
    now = utcnow()
    await db[SCHEDULER_STATE].update_one({"_id": "distribution_tick"}, {"$set": {"at": now}}, upsert=True)   # the page's "scheduler running" check
    token = await acquire_lock("distribution_autopilot", ttl_seconds=300)
    if token is None:
        return None
    try:
        state = await db[SCHEDULER_STATE].find_one({"_id": "distribution_queue"}) or {}
        built = None
        if aware(state.get("last_build_hour")) != _hour(now):
            built = (await rebuild(db, "hourly", now))["queued"]
        try:
            await creator.create_missing(db)
        except Exception:  # noqa: BLE001 - writing captions must never stop publishing
            log.exception("post creation failed")
        return {"rebuilt": built, **(await publish_due(db, now))}
    finally:
        await release_lock("distribution_autopilot", token)


# ------------------------------------------------------------------ admin actions

async def set_paused(db, paused: bool) -> None:
    await _set(db, {"paused": paused})


async def set_country(db, code: str, on: bool) -> bool:
    if code not in country_codes():
        return False
    await _set(db, {f"countries.{code}": on})
    await rebuild(db, "country")
    return True


async def set_rules(db, fields: Dict[str, Any]) -> None:
    await _set(db, fields)
    await rebuild(db, "settings")


async def skip(db, item_id: str) -> Optional[str]:
    """Takes a keyword out of the queue until the end of that slot's hour; the next keyword moves up. None = unknown, 'locked' = already going out."""
    item = await db[DIST_QUEUE].find_one({"_id": item_id})
    if item is None:
        return None
    if item.get("started") or aware(item["slot_at"]) <= utcnow():
        return "locked"
    until = _hour(aware(item["slot_at"])) + timedelta(hours=1)
    await db[DIST_SKIPS].update_one({"_id": item["keyword_id"]}, {"$set": {"keyword_id": item["keyword_id"], "until": until}}, upsert=True)
    await db[DIST_SETTINGS].update_one({"_id": "queue"}, {"$pull": {"pinned": item["keyword_id"]}})
    if item.get("moved"):
        await db[DIST_SENDS].delete_many({"item_id": item_id})
        await db[DIST_QUEUE].delete_one({"_id": item_id})
    await rebuild(db, "skip")
    return "ok"


async def pin(db, keyword_id: str, pinned: bool) -> Optional[str]:
    if await db[TREND_KEYWORDS].find_one({"_id": keyword_id}, {"_id": 1}) is None:
        return None
    await db[DIST_SETTINGS].update_one({"_id": "queue"}, {"$addToSet" if pinned else "$pull": {"pinned": keyword_id}}, upsert=True)
    await db[DIST_SKIPS].delete_one({"_id": keyword_id})
    await rebuild(db, "pin")
    return "ok"


# ------------------------------------------------------------------ the page

def _send_view(s: dict, paused: bool, now: datetime) -> dict:
    status = s["status"]
    if status == "queued" and paused and aware(s["at"]) <= now:
        status = "held"
    return {"id": s["_id"], "account_id": s["account_id"], "platform": s["platform"], "account_name": s["account_name"], "at": aware(s["at"]),
            "status": status, "post_url": s.get("post_url"), "error": s.get("error")}


def _state(sends: List[dict], paused: bool) -> str:
    st = [s["status"] for s in sends]
    if st and all(x == "published" for x in st):
        return "posted"
    if any(x in ("failed", "missed") for x in st) and not any(x in ("queued", "held", "sending") for x in st):
        return "posted" if "published" in st else "failed"
    if any(x in ("sending", "published") for x in st):
        return "posting"
    return "paused" if paused else "waiting"


async def queue_view(db, now: Optional[datetime] = None) -> dict:
    now = now or utcnow()
    cfg = await get_config(db)
    start = _hour(now)
    items = await db[DIST_QUEUE].find({"slot_at": {"$gte": start, "$lt": start + timedelta(hours=cfg["hours_ahead"])}, "source": {"$ne": "manual"}}).sort("slot_at", 1).to_list(length=500)
    sends = await db[DIST_SENDS].find({"item_id": {"$in": [i["_id"] for i in items]}}).sort("at", 1).to_list(length=5000)
    by_item: Dict[str, list] = {}
    for s in sends:
        by_item.setdefault(s["item_id"], []).append(_send_view(s, cfg["paused"], now))
    hours = []
    for h in range(cfg["hours_ahead"]):
        hs = start + timedelta(hours=h)
        rows = []
        for i in items:
            if _hour(aware(i["slot_at"])) != hs:
                continue
            sv = by_item.get(i["_id"], [])
            rows.append({"id": i["_id"], "slot_at": aware(i["slot_at"]), "keyword_id": i["keyword_id"], "keyword": i["keyword"], "country": i["country"],
                         "country_name": country_name(i["country"]), "traffic_label": i.get("traffic_label"), "growth_pct": i.get("growth_pct"),
                         "score": i["score"], "parts": i["parts"], "pinned": i.get("pinned", False),
                         "locked": bool(i.get("started")) or aware(i["slot_at"]) <= now,
                         "article": {"id": i["article"]["id"], "slug": i["article"]["slug"], "headline": i["article"]["headline"], "image_url": i["article"].get("image_url"),
                                     "source": i["article"].get("source", "article")},
                         "preview": bool(i.get("preview")), "sends": sv, "not_sent": i.get("not_sent", []), "state": _state(sv, cfg["paused"])})
        hours.append({"start": hs, "end": hs + timedelta(hours=1), "kind": "now" if h == 0 else "provisional", "items": rows})
    for rank, row in enumerate((r for hr in hours for r in hr["items"]), 1):
        row["rank"] = rank
    last = await db[DIST_RUNS].find({}).sort([("at", -1), ("seq", -1)]).limit(1).to_list(length=1)
    runs = await db[DIST_RUNS].find({"at": {"$gte": start.replace(hour=0)}}, {"skipped": 0, "rising": 0}).sort([("at", -1), ("seq", -1)]).to_list(length=48)
    accts = await _healthy_accounts(db)
    active = await db[TREND_KEYWORDS].find({"active": True}, {"countries": 1}).to_list(length=5000)
    countries = []
    for code in country_codes():
        mine = [a for a in accts if workspace_code(a.get("workspace", "")) == code]
        countries.append({"code": code, "name": country_name(code), "on": _is_on(cfg, code),
                          "accounts": [{"id": a["_id"], "platform": a["platform"], "name": a["name"]} for a in mine],
                          "trending": len(active) if code == WORLDWIDE else sum(code in k.get("countries", []) for k in active)})
    day = start.replace(hour=0)
    return {
        "autopilot": {"paused": cfg["paused"], "last_run_at": aware(last[0]["at"]) if last else None, "next_rebuild_at": start + timedelta(hours=1),
                      "scheduler_running": await scheduler_running(db, now),
                      "published_today": await db[DIST_SENDS].count_documents({"status": "published", "finished_at": {"$gte": day}}),
                      "failed_today": await db[DIST_SENDS].count_documents({"status": "failed", "finished_at": {"$gte": day}}),
                      "site_url_set": bool(get_settings().distribution_site_url), "preview": not accts,
                      "posts_today": sum((await posts_per_day(db, *day_bounds(now))).values())},
        "rules": {k: cfg[k] for k in ("weights", "threshold", "per_hour", "gap_minutes", "hours_ahead", "source", "top_n", "max_per_day")},
        "countries": countries,
        "hours": hours,
        "skipped": last[0]["skipped"] if last else [],
        "skipped_total": last[0]["skipped_total"] if last else 0,
        "rising": last[0]["rising"] if last else [],
        "runs": [{"at": aware(r["at"]), "trigger": r["trigger"], "scored": r["scored"], "queued": r["queued"], "skipped": r["skipped_total"]} for r in runs],
    }
