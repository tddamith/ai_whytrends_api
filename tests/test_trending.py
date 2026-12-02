import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from mongomock_motor import AsyncMongoMockClient

import app.core.database as dbmod
from app.modules.trending import service as trending
from app.main import app
from app.core.rate_limit import limiter
from tests.test_ai_layer import make_key

XML = """<?xml version="1.0"?><rss xmlns:ht="https://trends.google.com/trending/rss" version="2.0"><channel>
<item><title>alpha</title><ht:approx_traffic>2,000+</ht:approx_traffic><pubDate>Tue, 1 Dec 2026 12:00:00 -0800</pubDate>
<ht:news_item><ht:news_item_title>N1</ht:news_item_title><ht:news_item_url>https://x.test/1</ht:news_item_url><ht:news_item_source>S</ht:news_item_source></ht:news_item></item>
<item><title>beta</title><ht:approx_traffic>500+</ht:approx_traffic></item></channel></rss>"""

calls = []


def handler(req: httpx.Request):
    calls.append(str(req.url))
    if req.url.params.get("geo") == "ZZ":
        return httpx.Response(404)
    return httpx.Response(200, content=XML.encode())


@pytest.fixture
async def client():
    db = AsyncMongoMockClient()["test"]
    dbmod._db_override = db
    trending._transport = httpx.MockTransport(handler)
    trending._cache.clear(); calls.clear(); limiter.hits.clear()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as c:
        c.db = db
        yield c
    dbmod._db_override = None
    trending._transport = None


async def test_trending_parses_caches_and_persists(client):
    h = {"X-API-Key": await make_key(client.db, "ai:read:trending")}
    r = await client.get("/ai/v1/trending/lk", headers=h)
    body = r.json()
    assert r.status_code == 200 and body["geo"] == "LK" and body["count"] == 2
    assert body["feed_url"] == "https://trends.google.com/trending/rss?geo=LK"
    assert body["items"][0]["approx_traffic"] == 2000 and body["items"][0]["news"][0]["url"] == "https://x.test/1"
    await client.get("/ai/v1/trending/LK", headers=h)
    assert len(calls) == 1  # second hit served from cache
    assert await client.db["trending_now"].count_documents({"geo": "LK"}) == 2
    # persisted data is queryable through the gateway
    q = await client.post("/ai/v1/query", headers=h, json={"dataset": "trending_now", "order_by": "approx_traffic"})
    assert q.status_code == 200 and q.json()["rows"][0]["title"] == "alpha"


async def test_bad_geo_and_unknown_country(client):
    h = {"X-API-Key": await make_key(client.db, "ai:read:trending")}
    assert (await client.get("/ai/v1/trending/usa", headers=h)).status_code == 422
    assert (await client.get("/ai/v1/trending/%2e%2e", headers=h)).status_code in (404, 422)
    assert (await client.get("/ai/v1/trending/ZZ", headers=h)).status_code == 404
    assert all("evil" not in c for c in calls)


async def test_requires_scope(client):
    h = {"X-API-Key": await make_key(client.db, "ai:read:trends")}
    assert (await client.get("/ai/v1/trending/US", headers=h)).status_code == 403
