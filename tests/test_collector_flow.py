import json
from datetime import timedelta

import httpx
import pytest

from app.core.config import get_settings
from app.core.database import COLLECTION_LOGS, DATA_SOURCES, SNAPSHOTS, TOPICS, utcnow
from app.core.redis import VERSION_KEY, acquire_lock, get_redis
from app.modules.collector import http as chttp
from app.modules.collector import ingest as ing
from app.modules.collector import scheduler, service
from app.modules.collector.models import CollectorError, RawTopic
from tests.conftest import google_xml


def raw(keyword="Alpha", country="US", source="google_trends", traffic=1000, rank=1):
    return RawTopic(keyword=keyword, country=country, source_key=source, source_type="x", source_url="u",
                    approx_traffic=traffic, traffic_label=f"{traffic}+" if traffic else None, rank=rank,
                    news=[{"title": "t", "url": f"https://n.test/{keyword}", "source": "s"}])


async def test_ingest_is_idempotent_within_a_bucket(tdb):
    now = ing.bucket_of(utcnow(), 10)   # aligned: +1 min is guaranteed to stay in the same bucket
    s1 = await ing.ingest(tdb, [raw(), raw()], "r1", now)           # exact duplicate in one batch
    s2 = await ing.ingest(tdb, [raw()], "r2", now + timedelta(minutes=1))   # same 10-min bucket
    assert s1["new_topics"] == 1 and s1["new_snapshots"] == 1 and s1["duplicates_skipped"] == 1
    assert s2["new_snapshots"] == 0 and s2["duplicates_skipped"] == 1
    assert await tdb[TOPICS].count_documents({}) == 1 and await tdb[SNAPSHOTS].count_documents({}) == 1
    assert (await tdb[TOPICS].find_one({}))["observation_count"] == 1


async def test_first_and_last_seen_and_history(tdb):
    t0 = utcnow().replace(minute=0, second=0, microsecond=0)
    for i, traffic in enumerate((1000, 2000, 5000)):
        await ing.ingest(tdb, [raw(traffic=traffic)], f"r{i}", t0 + timedelta(minutes=10 * i))
    d = await tdb[TOPICS].find_one({})
    assert d["observation_count"] == 3 and d["first_seen"].replace(tzinfo=None) == t0.replace(tzinfo=None)
    assert d["last_seen"].replace(tzinfo=None) == (t0 + timedelta(minutes=20)).replace(tzinfo=None)
    assert d["approx_traffic"] == 5000


async def test_same_keyword_from_two_sources_is_one_topic_per_country(tdb):
    now = utcnow()
    await ing.ingest(tdb, [raw("Flood Alert", source="google_trends")], "r1", now)
    await ing.ingest(tdb, [raw("flood alert!", source="gdelt", traffic=None)], "r2", now)
    await ing.ingest(tdb, [raw("Flood Alert", country="GB")], "r3", now)
    assert await tdb[TOPICS].count_documents({}) == 2                       # US merged, GB separate
    us = await tdb[TOPICS].find_one({"country": "US"})
    assert sorted(us["sources"]) == ["gdelt", "google_trends"] and us["approx_traffic"] == 1000


def google_only_transport(fail_geo=None, calls=None):
    def h(req: httpx.Request):
        if calls is not None:
            calls.append(str(req.url))
        geo = req.url.params.get("geo")
        if geo == fail_geo:
            return httpx.Response(404)
        return httpx.Response(200, content=google_xml(a=f"alpha {geo}"))
    return httpx.MockTransport(h)


async def only_source(db, key):
    await db[DATA_SOURCES].update_many({"key": {"$ne": key}}, {"$set": {"enabled": False}})


async def test_collects_all_configured_countries_and_isolates_failures(tdb):
    await only_source(tdb, "google_trends")
    calls = []
    chttp._transport = google_only_transport(fail_geo="JP", calls=calls)
    run_id = await service.start_run(tdb, "manual")
    res = await service.run_collection(tdb, run_id)
    assert res["status"] == "partial" and res["ok"] == 12 and res["error"] == 1
    assert len({c.split("geo=")[1] for c in calls}) == 13                  # 13 default countries fetched
    assert await tdb[TOPICS].count_documents({}) == 24                      # 12 countries x 2 topics
    log = await tdb[COLLECTION_LOGS].find_one({"kind": "task", "country": "JP"})
    assert log["status"] == "error" and "404" in log["error"] and log["attempts"] == 1   # permanent: not retried
    src = await tdb[DATA_SOURCES].find_one({"key": "google_trends"})
    assert src["last_status"] == "partial" and src["last_error"] and src["consecutive_failures"] == 0
    run = await tdb[COLLECTION_LOGS].find_one({"kind": "run", "run_id": run_id})
    assert run["status"] == "partial" and run["finished_at"] is not None


async def test_rerun_does_not_duplicate_and_invalidates_cache(tdb):
    await only_source(tdb, "google_trends")
    chttp._transport = google_only_transport()
    await service.run_collection(tdb, await service.start_run(tdb, "manual"))
    v1 = await get_redis().get(VERSION_KEY)
    n_topics, n_snaps = await tdb[TOPICS].count_documents({}), await tdb[SNAPSHOTS].count_documents({})
    res = await service.run_collection(tdb, await service.start_run(tdb, "manual"))
    assert await tdb[TOPICS].count_documents({}) == n_topics == 26
    assert await tdb[SNAPSHOTS].count_documents({}) == n_snaps                # same bucket => nothing new
    assert res["new_snapshots"] == 0 and await get_redis().get(VERSION_KEY) != v1


async def test_retries_transient_errors_then_succeeds(tdb):
    seq = iter([503, 429, 200])
    chttp._transport = httpx.MockTransport(lambda r: httpx.Response(next(seq), content=b"<rss/>"))
    body, attempts = await chttp.fetch_bytes("https://x.test/f")
    assert attempts == 3 and body == b"<rss/>"


async def test_gives_up_after_max_attempts(tdb):
    n = {"c": 0}

    def h(r):
        n["c"] += 1
        return httpx.Response(500)
    chttp._transport = httpx.MockTransport(h)
    with pytest.raises(CollectorError) as e:
        await chttp.fetch_bytes("https://x.test/f")
    assert n["c"] == get_settings().retry_attempts and e.value.retryable


async def test_gdelt_rate_limit_text_is_retried(tdb):
    from app.modules.collector.sources import gdelt
    arts = [{"title": f"Storm warning issued for coast {i}", "url": f"https://x.test/{i}", "domain": "x.test"} for i in range(4)]
    seq = iter([httpx.Response(200, content=b"Please limit requests to one every 5 seconds"),
                httpx.Response(200, content=json.dumps({"articles": arts}).encode())])
    chttp._transport = httpx.MockTransport(lambda r: next(seq))
    items, attempts = await gdelt.collect({"key": "gdelt", "url": gdelt.API_URL}, "LK")
    assert attempts == 2 and items and items[0].approx_traffic is None


async def test_source_already_locked_is_skipped(tdb):
    await only_source(tdb, "google_trends")
    chttp._transport = google_only_transport()
    assert await acquire_lock("collect:google_trends", 60)
    res = await service.run_collection(tdb, await service.start_run(tdb, "manual"))
    assert res["skipped_sources"] == ["google_trends"] and res["status"] == "skipped"
    assert await tdb[TOPICS].count_documents({}) == 0


async def test_scheduler_runs_only_due_sources(tdb):
    await only_source(tdb, "google_trends")
    chttp._transport = google_only_transport()
    assert await scheduler.due_sources(tdb) == ["google_trends"]
    assert await scheduler.tick(tdb) == ["google_trends"]
    assert await scheduler.due_sources(tdb) == []                             # interval not elapsed
    await tdb[DATA_SOURCES].update_one({"key": "google_trends"}, {"$set": {"last_run_at": utcnow() - timedelta(minutes=16)}})
    assert await scheduler.due_sources(tdb) == ["google_trends"]


async def test_seed_does_not_overwrite_db_edits(tdb):
    from app.modules.collector.seed import seed_defaults
    await tdb[DATA_SOURCES].update_one({"key": "google_trends"}, {"$set": {"interval_minutes": 5, "enabled": False}})
    await seed_defaults(tdb)
    d = await tdb[DATA_SOURCES].find_one({"key": "google_trends"})
    assert d["interval_minutes"] == 5 and d["enabled"] is False


async def test_gdelt_concurrent_countries_are_serialised_without_loop_errors(tdb):
    import asyncio
    from app.modules.collector.sources import gdelt
    arts = [{"title": f"Storm warning issued for coast {i}", "url": f"https://x.test/{i}", "domain": "x.test"} for i in range(4)]
    active = {"n": 0, "max": 0}

    async def handler(req: httpx.Request):
        active["n"] += 1
        active["max"] = max(active["max"], active["n"])
        await asyncio.sleep(0.01)
        active["n"] -= 1
        return httpx.Response(200, content=json.dumps({"articles": arts}).encode())
    chttp._transport = httpx.MockTransport(handler)
    res = await asyncio.gather(*[gdelt.collect({"key": "gdelt", "url": gdelt.API_URL}, c) for c in ("US", "GB", "LK", "IN")])
    assert all(items for items, _ in res) and active["max"] == 1      # never more than one in flight


async def test_out_of_order_ingest_never_moves_last_seen_backwards(tdb):
    t = ing.bucket_of(utcnow(), 10)
    await ing.ingest(tdb, [raw(traffic=3000)], "r1", t)
    await ing.ingest(tdb, [raw(traffic=1000)], "r2", t - timedelta(minutes=30))     # late / backfilled observation
    d = await tdb[TOPICS].find_one({})
    assert d["observation_count"] == 2
    assert d["first_seen"].replace(tzinfo=None) == (t - timedelta(minutes=30)).replace(tzinfo=None)
    assert d["last_seen"].replace(tzinfo=None) == t.replace(tzinfo=None)
