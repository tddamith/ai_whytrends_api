"""Idempotent ingestion: normalise -> dedupe -> upsert topic -> upsert snapshot -> refresh history metrics."""
import hashlib
from datetime import datetime, timedelta, timezone
from typing import Dict, List

from app.core.config import get_settings
from app.core.database import HEADLINES, SNAPSHOTS, TOPICS, utcnow
from app.modules.collector.metrics import compute_metrics
from app.modules.collector.models import RawTopic
from app.modules.collector.normalize import classify_category, normalize_keyword, topic_id


def bucket_of(now: datetime, minutes: int) -> datetime:
    epoch = int(now.timestamp())
    step = minutes * 60
    return datetime.fromtimestamp(epoch - epoch % step, tz=timezone.utc)


def _merge_news(old: List[dict], new: List[dict], cap: int = 20) -> List[dict]:
    seen, out = set(), []
    for n in list(new) + list(old):
        k = n.get("url") or n.get("title")
        if k and k not in seen:
            seen.add(k)
            out.append(n)
    return out[:cap]


def headline_id(url: str) -> str:
    """Same id the website uses for /news/{slug}-{id}: first 24 hex chars of sha1(url)."""
    return hashlib.sha1(url.encode()).hexdigest()[:24]


async def save_headlines(db, tid: str, keyword: str, country: str, category: str, items: List[dict], now: datetime) -> int:
    """Keep every news headline of a topic in its own collection, so articles survive after the topic leaves the live feed."""
    saved = 0
    for n in items:
        url, title = n.get("url"), (n.get("title") or "").strip()
        if not title or not isinstance(url, str) or not url.startswith(("http://", "https://")):
            continue
        fields = {"title": title[:500], "source": n.get("source"), "topic_id": tid, "keyword": keyword, "category": category}
        if n.get("image"):
            fields["image"] = n["image"]
        res = await db[HEADLINES].update_one(
            {"_id": headline_id(url)},
            {"$set": fields, "$max": {"last_seen": now}, "$min": {"first_seen": now},
             "$setOnInsert": {"url": url, "country": country, "created_at": now}, "$addToSet": {"countries": country}},
            upsert=True)
        saved += 1 if res.upserted_id is not None else 0
    return saved


async def ingest(db, items: List[RawTopic], run_id: str, now: datetime = None) -> Dict[str, int]:
    s, now = get_settings(), (now or utcnow())
    bucket = bucket_of(now, s.snapshot_bucket_minutes)
    stats = {"items": len(items), "new_headlines": 0, "new_topics": 0, "updated_topics": 0, "new_snapshots": 0, "duplicates_skipped": 0}
    seen_in_batch = set()

    for it in items:
        norm = normalize_keyword(it.keyword)
        if not norm:
            continue
        tid = topic_id(it.country, norm)
        if (tid, it.source_key) in seen_in_batch:       # exact duplicate inside the same batch
            stats["duplicates_skipped"] += 1
            continue
        seen_in_batch.add((tid, it.source_key))

        snap = await db[SNAPSHOTS].update_one(
            {"topic_id": tid, "source": it.source_key, "bucket": bucket},
            {"$setOnInsert": {"country": it.country, "observed_at": now, "approx_traffic": it.approx_traffic,
                              "traffic_label": it.traffic_label, "rank": it.rank, "news_count": len(it.news),
                              "mentions": it.mentions, "run_id": run_id}},
            upsert=True)
        is_new_snapshot = snap.upserted_id is not None
        if not is_new_snapshot:
            stats["duplicates_skipped"] += 1            # same topic/source/time-bucket already ingested

        existing = await db[TOPICS].find_one({"_id": tid}, {"news": 1, "category": 1, "category_source": 1, "approx_traffic": 1})
        news = _merge_news((existing or {}).get("news", []), it.news)
        if it.category:
            category, cat_src = it.category.lower(), "feed"
        else:
            category = classify_category(it.keyword, " ".join(n.get("title") or "" for n in news))
            cat_src = "inferred"

        set_fields = {"news": news, "news_count": len(news), "category": category,
                      "category_source": cat_src, "source_url": it.source_url, "last_rank": it.rank}
        if it.approx_traffic is not None:
            set_fields.update(approx_traffic=it.approx_traffic, approx_traffic_label=it.traffic_label)
        if it.image:
            set_fields["image"] = it.image
        if it.mentions is not None:
            set_fields["mentions"] = it.mentions
        if it.published_at:
            set_fields["published_at"] = it.published_at
        update = {"$set": set_fields,
                  "$setOnInsert": {"keyword": it.keyword, "normalized_keyword": norm, "country": it.country,
                                   "created_at": now},
                  # min/max keep these correct even if observations are ingested out of order (late or backfilled data)
                  "$min": {"first_seen": now}, "$max": {"last_seen": now},
                  "$addToSet": {"sources": it.source_key}}
        if is_new_snapshot:
            update["$inc"] = {"observation_count": 1}
        res = await db[TOPICS].update_one({"_id": tid}, update, upsert=True)
        stats["new_headlines"] += await save_headlines(db, tid, it.keyword, it.country, category, it.news, now)
        stats["new_topics" if res.upserted_id is not None else "updated_topics"] += 1
        if is_new_snapshot:
            stats["new_snapshots"] += 1
            await refresh_metrics(db, tid, now)
    return stats


async def refresh_metrics(db, tid: str, now: datetime) -> None:
    s = get_settings()
    since = now - timedelta(hours=24)
    snaps = await db[SNAPSHOTS].find({"topic_id": tid, "observed_at": {"$gte": since}},
                                     {"approx_traffic": 1, "observed_at": 1}).sort("observed_at", 1).to_list(length=1000)
    m = compute_metrics(snaps, s.min_observations_for_growth)
    await db[TOPICS].update_one({"_id": tid}, {"$set": {"frequency_24h": m["frequency"], "growth_pct": m["growth_pct"],
                                                        "growth_status": m["growth_status"]}})
