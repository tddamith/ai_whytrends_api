
import pytest
from httpx import ASGITransport, AsyncClient
from mongomock_motor import AsyncMongoMockClient

import app.core.database as dbmod
from app.core.database import API_KEYS, AUDIT_LOG, utcnow
from app.main import app
from app.core.rate_limit import limiter
from app.modules.auth.service import generate_key, hash_key


@pytest.fixture
async def client():
    db = AsyncMongoMockClient()["test"]
    dbmod._db_override = db
    limiter.hits.clear()
    await db["trends"].insert_many([
        {"keyword": "ai", "region": "US", "score": 9.1, "source": "x", "submitted_by_email": "a@b.c", "created_at": utcnow()},
        {"keyword": "ev", "region": "LK", "score": 4.0, "source": "y", "created_at": utcnow()},
    ])
    # lifespan not run by ASGITransport; DB is already injected
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as c:
        c.db = db
        yield c
    dbmod._db_override = None


async def make_key(db, scopes, **extra) -> str:
    raw = generate_key()
    await db[API_KEYS].insert_one({"name": "t", "key_hash": hash_key(raw), "scopes": scopes.split(),
                                   "revoked": False, "expires_at": None, **extra})
    return raw


Q = {"dataset": "trends", "order_by": "score"}


async def test_no_key_rejected(client):
    assert (await client.post("/ai/v1/query", json=Q)).status_code == 401


async def test_revoked_key_rejected(client):
    k = await make_key(client.db, "ai:read:trends", revoked=True)
    assert (await client.post("/ai/v1/query", json=Q, headers={"X-API-Key": k})).status_code == 401


async def test_missing_scope_denied(client):
    k = await make_key(client.db, "other")
    assert (await client.post("/ai/v1/query", json=Q, headers={"X-API-Key": k})).status_code == 403


async def test_ok_pii_hidden_and_audited(client):
    k = await make_key(client.db, "ai:read:trends")
    r = await client.post("/ai/v1/query", json=Q, headers={"X-API-Key": k})
    assert r.status_code == 200 and r.json()["count"] == 2
    assert r.json()["rows"][0]["keyword"] == "ai"  # sorted by score desc
    assert "submitted_by_email" not in r.text and "_id" not in r.text
    assert await client.db[AUDIT_LOG].count_documents({"outcome": "ok"}) == 1


async def test_pii_field_blocked(client):
    h = {"X-API-Key": await make_key(client.db, "ai:read:trends")}
    assert (await client.post("/ai/v1/query", json={**Q, "select": ["submitted_by_email"]}, headers=h)).status_code == 422
    f = {"field": "submitted_by_email", "op": "eq", "value": "a@b.c"}
    assert (await client.post("/ai/v1/query", json={**Q, "filters": [f]}, headers=h)).status_code == 422


async def test_nosql_operator_injection_rejected(client):
    h = {"X-API-Key": await make_key(client.db, "ai:read:trends")}
    f = {"field": "keyword", "op": "eq", "value": {"$ne": ""}}
    assert (await client.post("/ai/v1/query", json={**Q, "filters": [f]}, headers=h)).status_code == 422


async def test_regex_is_escaped(client):
    h = {"X-API-Key": await make_key(client.db, "ai:read:trends")}
    f = {"field": "keyword", "op": "contains", "value": ".*"}
    r = await client.post("/ai/v1/query", json={**Q, "filters": [f]}, headers=h)
    assert r.status_code == 200 and r.json()["count"] == 0


async def test_rate_limit(client):
    h = {"X-API-Key": await make_key(client.db, "ai:read:trends")}
    codes = [(await client.get("/ai/v1/datasets", headers=h)).status_code for _ in range(7)]
    assert codes[:5] == [200] * 5 and codes[-1] == 429
