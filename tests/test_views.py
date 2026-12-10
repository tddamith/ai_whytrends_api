from tests.test_ai_layer import make_key


async def test_view_counter(tclient):
    h = {"X-API-Key": await make_key(tclient.db, "news:read")}
    assert (await tclient.get("/api/v1/views/abc-123")).status_code == 401
    assert (await tclient.get("/api/v1/views/abc-123", headers=h)).json()["views"] == 0
    assert (await tclient.post("/api/v1/views/abc-123", headers=h)).json()["views"] == 1
    assert (await tclient.post("/api/v1/views/abc-123", headers=h)).json()["views"] == 2
    await tclient.post("/api/v1/views/other", headers=h)
    assert (await tclient.get("/api/v1/views/abc-123", headers=h)).json()["views"] == 2
    r = await tclient.get("/api/v1/views?keys=abc-123,other,none", headers=h)
    assert r.json()["items"] == {"abc-123": 2, "other": 1, "none": 0}
    assert (await tclient.post("/api/v1/views/Bad_Key!", headers=h)).status_code == 422


async def test_view_needs_scope(tclient):
    h = {"X-API-Key": await make_key(tclient.db, "trends:read")}
    assert (await tclient.post("/api/v1/views/abc", headers=h)).status_code == 403
