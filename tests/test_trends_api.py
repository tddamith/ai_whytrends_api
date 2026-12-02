import asyncio
from datetime import timedelta

import httpx

from app.core.database import utcnow
from app.core.redis import get_redis
from app.modules.collector import http as chttp
from app.modules.collector import ingest as ing
from app.modules.collector import service
from app.modules.collector.models import RawTopic
from tests.conftest import google_xml
from tests.test_ai_layer import make_key


def raw(keyword, country, traffic=1000, news=2, source="google_trends", rank=1):
    return RawTopic(keyword=keyword, country=country, source_key=source, source_type="x", source_url="u",
                    approx_traffic=traffic, traffic_label=f"{traffic}+" if traffic else None, rank=rank,
                    news=[{"title": "football match", "url": f"https://n.test/{keyword}/{country}/{i}", "source": "s"} for i in range(news)])


async def seeded(c):
    now = utcnow()
    await ing.ingest(c.db, [raw("Arsenal vs Chelsea", "GB", 5000), raw("Election results", "GB", 2000, rank=2)], "r", now)
    await ing.ingest(c.db, [raw("Arsenal vs Chelsea", "US", 1000), raw("Tech launch", "US", 200, rank=2)], "r", now)
    await ing.ingest(c.db, [raw("Arsenal vs Chelsea", "LK", 100)], "r", now)
    await ing.ingest(c.db, [raw("Local story", "LK", None, source="gdelt")], "r", now)
    return {"X-API-Key": await make_key(c.db, "trends:read trends:collect")}


async def test_requires_auth_and_scope(tclient):
    assert (await tclient.get("/api/v1/trends")).status_code == 401
    h = {"X-API-Key": await make_key(tclient.db, "trends:read")}
    assert (await tclient.get("/api/v1/trends", headers=h)).status_code == 200
    assert (await tclient.post("/api/v1/trends/collect", headers=h)).status_code == 403


async def test_list_filters_search_sort_pagination(tclient):
    h = await seeded(tclient)
    g = lambda qs: tclient.get("/api/v1/trends" + qs, headers=h)  # noqa: E731
    assert (await g("")).json()["total"] == 6
    r = (await g("?country=gb")).json()
    assert r["total"] == 2 and {i["country"] for i in r["items"]} == {"GB"}
    assert (await g("?q=arsenal")).json()["total"] == 3
    assert (await g("?q=a.s")).json()["total"] == 0                     # '.' is literal, not a regex wildcard
    assert (await g("?q=.*")).json()["total"] == 0                      # punctuation-only search matches nothing
    assert (await g("?source=gdelt")).json()["total"] == 1
    r = (await g("?sort=approx_traffic&order=desc&page_size=2")).json()
    assert [i["approx_traffic"] for i in r["items"]] == [5000, 2000] and r["pages"] == 3
    r2 = (await g("?sort=approx_traffic&order=desc&page_size=2&page=2")).json()
    assert {i["id"] for i in r["items"]}.isdisjoint({i["id"] for i in r2["items"]})
    cats = {i["category"] for i in (await g("")).json()["items"]}
    assert "sports" in cats and (await g("?category=sports")).json()["total"] >= 1
    assert (await g("?category=bogus")).status_code == 422
    assert (await g("?page_size=1000")).status_code == 422
    assert (await g("?sort=$where")).status_code == 422                   # sort is allow-listed
    assert (await g("?country=USA")).status_code == 422


async def test_detail_and_404(tclient):
    h = await seeded(tclient)
    tid = (await tclient.get("/api/v1/trends?country=US&q=tech", headers=h)).json()["items"][0]["id"]
    d = (await tclient.get(f"/api/v1/trends/{tid}", headers=h)).json()
    assert d["keyword"] == "Tech launch" and len(d["news"]) == 2 and "lower-bound" in d["traffic_note"]
    assert (await tclient.get("/api/v1/trends/" + "0" * 24, headers=h)).status_code == 404
    assert (await tclient.get("/api/v1/trends/not-an-id", headers=h)).status_code == 422


async def test_worldwide_top10_is_cross_country_count_not_summed_volume(tclient):
    h = await seeded(tclient)
    r = (await tclient.get("/api/v1/trends/worldwide/top10", headers=h)).json()
    top = r["items"][0]
    assert top["keyword"] == "Arsenal vs Chelsea" and top["country_count"] == 3 and top["position"] == 1
    assert [c["country"] for c in top["countries"]] == ["GB", "US", "LK"]   # per-country metrics preserved
    assert "global_traffic" not in top and "total_traffic" not in top and "approx_traffic" not in top
    assert "NOT an official global" in r["methodology"] and len(r["items"]) <= 10


async def test_countries_and_statistics(tclient):
    h = await seeded(tclient)
    c = (await tclient.get("/api/v1/trends/countries", headers=h)).json()["items"]
    assert len(c) == 13 and {x["code"] for x in c} >= {"US", "GB", "LK", "IN", "AU", "CA", "DE", "JP", "BR", "SG", "FR", "PK", "AE"}
    assert next(x for x in c if x["code"] == "GB")["active_topics"] == 2
    s = (await tclient.get("/api/v1/trends/statistics", headers=h)).json()
    assert s["total_topics"] == 6 and s["by_country"]["GB"] == 2 and s["by_source"]["gdelt"] == 1 and s["total_snapshots"] == 6


async def test_history_growth_only_with_enough_observations(tclient):
    h = {"X-API-Key": await make_key(tclient.db, "trends:read")}
    t0 = ing.bucket_of(utcnow() - timedelta(hours=1), 10)
    await ing.ingest(tclient.db, [raw("Rising", "US", 1000)], "r", t0)
    tid = (await tclient.get("/api/v1/trends?q=rising", headers=h)).json()["items"][0]["id"]
    m = (await tclient.get(f"/api/v1/trends/history/{tid}", headers=h)).json()["metrics"]
    assert m["growth_pct"] is None and m["growth_status"] == "insufficient_data"
    for i, tr in ((1, 1500), (2, 2000)):
        await ing.ingest(tclient.db, [raw("Rising", "US", tr)], "r", t0 + timedelta(minutes=10 * i))
    await get_redis().incr("trends:cache_version")                         # simulate collection finishing
    r = (await tclient.get(f"/api/v1/trends/history/{tid}", headers=h)).json()
    assert r["metrics"]["growth_pct"] == 100.0 and r["metrics"]["frequency"] == 3
    assert [p["approx_traffic"] for p in r["points"]] == [1000, 1500, 2000]
    item = (await tclient.get("/api/v1/trends?q=rising", headers=h)).json()["items"][0]
    assert item["growth_pct"] == 100.0 and item["frequency_24h"] == 3 and item["observation_count"] == 3


async def test_responses_are_cached_in_redis_until_collection_invalidates(tclient):
    h = await seeded(tclient)
    assert (await tclient.get("/api/v1/trends", headers=h)).json()["total"] == 6
    assert any(k.startswith("trends:0:list:") for k in await get_redis().keys("*"))
    await ing.ingest(tclient.db, [raw("Brand new", "US")], "r", utcnow())
    assert (await tclient.get("/api/v1/trends", headers=h)).json()["total"] == 6    # served from cache
    await get_redis().incr("trends:cache_version")
    assert (await tclient.get("/api/v1/trends", headers=h)).json()["total"] == 7


async def test_works_when_redis_is_down(tclient, monkeypatch):
    h = await seeded(tclient)
    import app.core.redis as r

    class Broken:
        def __getattr__(self, _):
            async def boom(*a, **k):
                raise ConnectionError("redis down")
            return boom
    monkeypatch.setattr(r, "_override", Broken())
    assert (await tclient.get("/api/v1/trends", headers=h)).json()["total"] == 6


async def test_manual_collect_end_to_end(tclient):
    h = await seeded(tclient)
    await tclient.db["data_sources"].update_many({"key": {"$ne": "google_trends"}}, {"$set": {"enabled": False}})
    chttp._transport = httpx.MockTransport(lambda req: httpx.Response(200, content=google_xml(a=f"fresh {req.url.params['geo']}")))
    busy = await service.start_run(tclient.db, "manual")                      # a run is in progress
    assert (await tclient.get("/api/v1/trends/collect/status", headers=h)).json()["running"] is True
    assert (await tclient.post("/api/v1/trends/collect", headers=h)).status_code == 409
    await tclient.db["collection_logs"].update_one({"run_id": busy}, {"$set": {"status": "ok"}})
    r = await tclient.post("/api/v1/trends/collect", headers=h, json={"countries": ["us", "LK"]})
    assert r.status_code == 202 and r.json()["status"] == "running"
    await asyncio.gather(*service._tasks)
    st = (await tclient.get("/api/v1/trends/collect/status", headers=h)).json()
    assert st["running"] is False and st["recent_runs"][0]["status"] == "ok"
    assert st["recent_runs"][0]["summary"]["tasks"] == 2
    assert {l["country"] for l in st["recent_logs"]} == {"US", "LK"}
    gt = next(s for s in st["sources"] if s["key"] == "google_trends")
    assert gt["last_status"] == "ok" and gt["last_items"] == 4
    assert (await tclient.get("/api/v1/trends?q=fresh us", headers=h)).json()["total"] == 1


async def test_aggregate_helper_supports_the_real_pymongo_awaitable_cursor_style():
    """Real PyMongo async: `await coll.aggregate(...)` yields the cursor. The mock returns it directly. The helper must handle both."""
    from app.core.database import aggregate

    class Cur:
        async def to_list(self, length=None):
            return [{"_id": "x", "n": 1}]

    class RealStyle:
        async def aggregate(self, pipeline):       # coroutine, like AsyncCollection.aggregate
            return Cur()

    class MockStyle:
        def aggregate(self, pipeline):             # plain call returning the cursor, like motor/mongomock
            return Cur()
    assert await aggregate(RealStyle(), []) == await aggregate(MockStyle(), []) == [{"_id": "x", "n": 1}]
