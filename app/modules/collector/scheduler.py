"""Interval scheduler. Each source has its own interval_minutes (editable in the data_sources collection).
Safe to run in several processes: per-source Redis locks stop double collection."""
import asyncio
import logging
from datetime import timedelta

from app.core.config import get_settings
from app.core.database import DATA_SOURCES, aware, utcnow
from app.modules.collector.service import run_collection, start_run
from app.modules.seo.auto import run_seo_refresh

log = logging.getLogger(__name__)


async def due_sources(db) -> list:
    now, due = utcnow(), []
    for src in await db[DATA_SOURCES].find({"enabled": True}).to_list(length=100):
        last = src.get("last_run_at")
        last = aware(last)
        if last is None or now - last >= timedelta(minutes=int(src.get("interval_minutes", 30))):
            due.append(src["key"])
    return due


async def tick(db) -> list:
    from app.modules.seo.publishing import publish_due
    try:
        await publish_due(db)          # scheduled articles
    except Exception:  # noqa: BLE001
        log.exception("scheduled publishing failed")
    try:
        from app.modules.social_posts.service import run_jobs
        await run_jobs(db)             # Claude social posts waiting to be written
    except Exception:  # noqa: BLE001
        log.exception("social post jobs failed")
    try:
        await run_seo_refresh(db)      # keywords + website sitemap refresh, every SEO_REFRESH_MINUTES
    except Exception:  # noqa: BLE001
        log.exception("seo refresh failed")
    keys = await due_sources(db)
    for key in keys:
        run_id = await start_run(db, "schedule", sources=[key])
        try:
            await run_collection(db, run_id, "schedule", source_keys=[key])
        except Exception:  # noqa: BLE001
            log.exception("scheduled run for %s failed", key)
    return keys


async def run_distribution_forever(db) -> None:
    """The social publishing queue on its own loop: a collection run takes minutes, and posts must go out at their minute."""
    from app.modules.distribution.queue import run_autopilot
    while True:
        try:
            await run_autopilot(db)    # hourly queue rebuild + due posts
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("distribution autopilot failed")
        await asyncio.sleep(get_settings().distribution_tick_seconds)


async def run_forever(db) -> None:
    log.info("scheduler started")
    distribution = asyncio.create_task(run_distribution_forever(db))
    try:
        while True:
            try:
                await tick(db)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("scheduler tick failed")
            await asyncio.sleep(get_settings().scheduler_tick_seconds)
    finally:
        distribution.cancel()
