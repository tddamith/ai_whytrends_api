"""Headlines sent by the website: saved by URL id, readable through the public endpoint."""
from app.core.database import API_KEYS, HEADLINES, utcnow
from app.modules.auth.service import hash_key
from app.modules.collector.ingest import headline_id
from scripts.import_trend_archive import parse

ROW = {"url": "https://n.test/story", "title": "Big match tonight", "source": "S1", "country": "LK", "keyword": "Big Match",
       "traffic": 500, "traffic_label": "500+", "published_at": "2026-12-01T10:00:00Z"}


async def _key(db, *scopes):
    await db[API_KEYS].insert_one({"name": "web", "key_hash": hash_key("k-" + "-".join(scopes)), "scopes": list(scopes),
                                   "revoked": False, "expires_at": None, "created_at": utcnow()})
    return {"X-API-Key": "k-" + "-".join(scopes)}


async def test_saved_headline_is_readable_by_id(tclient):
    h = await _key(tclient.db, "news:discover")
    r = await tclient.post("/api/v1/headlines", json={"items": [ROW, ROW]}, headers=h)
    assert r.json() == {"received": 2, "new": 1}
    assert (await tclient.post("/api/v1/headlines", json={"items": [{**ROW, "country": "IN"}]}, headers=h)).json()["new"] == 0

    d = (await tclient.get(f"/api/public/v1/headlines/{headline_id(ROW['url'])}")).json()
    assert d["title"] == "Big match tonight" and d["country"] == "LK" and sorted(d["countries"]) == ["IN", "LK"]
    assert d["topic"]["keyword"] == "Big Match" and d["topic"]["approx_traffic"] == 500
    assert await tclient.db[HEADLINES].count_documents({}) == 1


async def test_saving_needs_the_scope_and_a_web_url(tclient):
    assert (await tclient.post("/api/v1/headlines", json={"items": [ROW]})).status_code == 401
    weak = await _key(tclient.db, "news:read")
    assert (await tclient.post("/api/v1/headlines", json={"items": [ROW]}, headers=weak)).status_code == 403
    ok = await _key(tclient.db, "news:discover")
    assert (await tclient.post("/api/v1/headlines", json={"items": [{**ROW, "url": "javascript:x"}]}, headers=ok)).status_code == 422


def test_archive_rows_are_converted_and_bad_ones_skipped():
    row = {"country": {"code": "LK"}, "trend": {"term": "Big Match", "traffic": 100, "publishedAt": 1797100200000},
           "item": {"url": "https://n.test/a", "title": "A"}, "image": "", "savedAt": 1797101969897}
    items, skipped = parse({"a": row, "b": {"item": {}}})
    assert skipped == 1 and items[0].keyword == "Big Match" and items[0].seen_at.year == 2026
