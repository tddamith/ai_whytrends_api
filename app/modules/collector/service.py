"""Collection orchestrator: concurrency, per-source locks, logging and source monitoring."""
import asyncio
import logging
import time
import uuid
from datetime import timedelta
from typing import Dict, List, Optional

from app.core.config import get_settings
from app.core.database import COLLECTION_LOGS, COUNTRIES, DATA_SOURCES, utcnow
from app.core.redis import acquire_lock, invalidate_trend_cache, release_lock
from app.modules.collector.ingest import ingest
from app.modules.collector.models import CollectorError
from app.modules.collector.sources import gdelt, google_rss, rss

log = logging.getLogger(__name__)
FETCHERS = {"google_trends_rss": google_rss.collect, "gdelt": gdelt.collect, "rss": rss.collect}
_tasks = set()  # keep references so fire-and-forget runs aren't garbage collected


def new_run_id() -> str:
    return uuid.uuid4().hex[:16]


async def is_run_active(db, within_minutes: int = 30) -> bool:
    since = utcnow() - timedelta(minutes=within_minutes)
    return await db[COLLECTION_LOGS].count_documents({"kind": "run", "status": "running", "started_at": {"$gte": since}}) > 0


async def start_run(db, trigger: str, countries: Optional[List[str]] = None, sources: Optional[List[str]] = None) -> str:
    run_id = new_run_id()
    await db[COLLECTION_LOGS].insert_one({"kind": "run", "run_id": run_id, "trigger": trigger, "status": "running",
                                          "started_at": utcnow(), "finished_at": None,
                                          "countries": countries, "sources": sources})
    return run_id


def spawn(coro) -> None:
    t = asyncio.create_task(coro)
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)


async def _one(db, sem, run_id: str, source: dict, country: str) -> Dict:
    started = utcnow()
    t0 = time.monotonic()
    entry = {"kind": "task", "run_id": run_id, "source": source["key"], "source_type": source["type"],
             "country": country, "started_at": started}
    async with sem:
        try:
            items, attempts = await FETCHERS[source["type"]](source, country)
            stats = await ingest(db, items, run_id)
            entry.update(status="ok", attempts=attempts, error=None, **stats)
        except CollectorError as e:
            entry.update(status="error", attempts=e.attempts, error=str(e)[:300], items=0)
        except Exception as e:  # noqa: BLE001 - one failing source/country must never stop the rest
            log.exception("collector crashed for %s/%s", source["key"], country)
            entry.update(status="error", attempts=1, error=f"{type(e).__name__}: {e}"[:300], items=0)
    entry.update(finished_at=utcnow(), duration_ms=int((time.monotonic() - t0) * 1000))
    await db[COLLECTION_LOGS].insert_one(dict(entry))
    return entry


async def run_collection(db, run_id: str, trigger: str = "manual",
                         countries: Optional[List[str]] = None, source_keys: Optional[List[str]] = None) -> Dict:
    s = get_settings()
    q = {"enabled": True}
    if source_keys:
        q["key"] = {"$in": source_keys}
    sources = await db[DATA_SOURCES].find(q).to_list(length=100)
    cq = {"enabled": True}
    if countries:
        cq["code"] = {"$in": [c.upper() for c in countries]}
    country_docs = await db[COUNTRIES].find(cq).to_list(length=300)
    sem = asyncio.Semaphore(s.collect_concurrency)
    summary = {"tasks": 0, "ok": 0, "error": 0, "new_topics": 0, "new_snapshots": 0, "skipped_sources": []}
    try:
        for src in sources:
            token = await acquire_lock(f"collect:{src['key']}", ttl_seconds=900)
            if token is None:
                summary["skipped_sources"].append(src["key"])   # another worker is already collecting it
                continue
            started = utcnow()
            try:
                if src["type"] == "rss":
                    targets = [src.get("country") or "ZZ"]
                elif src["type"] == "gdelt":
                    targets = [c["code"] for c in country_docs if c.get("gdelt_code")]
                else:
                    targets = [c["code"] for c in country_docs]
                results = await asyncio.gather(*[_one(db, sem, run_id, src, c) for c in targets])
            finally:
                await release_lock(f"collect:{src['key']}", token)
            ok = [r for r in results if r["status"] == "ok"]
            errs = [r for r in results if r["status"] == "error"]
            status = "ok" if ok and not errs else ("partial" if ok else ("error" if errs else "empty"))
            await db[DATA_SOURCES].update_one({"key": src["key"]}, {
                "$set": {"last_run_at": started, "last_status": status,
                         "last_error": errs[0]["error"] if errs else None,
                         "last_items": sum(r.get("items", 0) for r in ok),
                         "last_duration_ms": sum(r["duration_ms"] for r in results),
                         "last_success_at": started if ok else src.get("last_success_at"),
                         "consecutive_failures": 0 if ok else src.get("consecutive_failures", 0) + 1},
                "$inc": {"total_runs": 1}})
            summary["tasks"] += len(results)
            summary["ok"] += len(ok)
            summary["error"] += len(errs)
            summary["new_topics"] += sum(r.get("new_topics", 0) for r in ok)
            summary["new_snapshots"] += sum(r.get("new_snapshots", 0) for r in ok)
        status = "skipped" if sources and summary["tasks"] == 0 else (
            "error" if summary["tasks"] and summary["ok"] == 0 else ("partial" if summary["error"] else "ok"))
    except Exception as e:  # noqa: BLE001
        log.exception("collection run %s failed", run_id)
        status, summary["error_message"] = "error", str(e)[:300]
    await db[COLLECTION_LOGS].update_one({"kind": "run", "run_id": run_id},
                                         {"$set": {"status": status, "finished_at": utcnow(), "summary": summary}})
    await invalidate_trend_cache()
    return {"run_id": run_id, "status": status, **summary}
