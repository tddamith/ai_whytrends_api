from datetime import timedelta

import httpx

from app.core.config import get_settings
from app.core.database import HEADLINES, SCHEDULER_STATE, TREND_KEYWORDS, utcnow
from app.modules.collector import ingest as ing
from app.modules.collector.models import RawTopic
from app.modules.seo import auto


def raw(keyword, country="US", traffic=1000, urls=("a",)):
    return RawTopic(keyword=keyword, country=country, source_key="google_trends", source_type="x", source_url="u", approx_traffic=traffic,
                    traffic_label=f"{traffic}+", rank=1, news=[{"title": f"Story {u}", "url": f"https://n.test/{keyword}/{u}", "source": "S"} for u in urls])


async def test_every_headline_is_saved_once_with_the_website_id(tdb):
    now = utcnow()
    s = await ing.ingest(tdb, [raw("Alpha", urls=("1", "2"))], "r1", now)
    await ing.ingest(tdb, [raw("Alpha", urls=("1", "2"))], "r2", now + timedelta(minutes=30))
    assert s["new_headlines"] == 2 and await tdb[HEADLINES].count_documents({}) == 2
    d = await tdb[HEADLINES].find_one({"_id": ing.headline_id("https://n.test/Alpha/1")})
    assert d["title"] == "Story 1" and d["country"] == "US" and d["topic_id"]


async def test_keywords_merge_countries_and_expire(tdb):
    now = utcnow()
    await ing.ingest(tdb, [raw("Alpha", "US", 2000), raw("Alpha", "GB", 500), raw("Beta", "US", 100)], "r1", now)
    r = await auto.refresh_keywords(tdb, now)
    assert r["keywords"] == 2
    a = await tdb[TREND_KEYWORDS].find_one({"_id": "alpha"})
    assert a["countries"] == ["GB", "US"] and a["max_traffic"] == 2000 and a["active"] and a["slug"] == "alpha"
    later = now + timedelta(hours=get_settings().keyword_active_hours + 1)
    r2 = await auto.refresh_keywords(tdb, later)
    assert r2["deactivated"] == 2 and not (await tdb[TREND_KEYWORDS].find_one({"_id": "alpha"}))["active"]


async def test_seo_refresh_runs_every_30_minutes_only(tdb, monkeypatch):
    calls = []

    async def fake_notify(client=None):
        calls.append(1)
        return {"status": "ok"}
    monkeypatch.setattr(auto, "notify_web", fake_notify)
    await ing.ingest(tdb, [raw("Alpha")], "r1", utcnow())
    first = await auto.run_seo_refresh(tdb)
    assert first and first["keywords"]["keywords"] == 1 and calls == [1]
    assert await auto.run_seo_refresh(tdb) is None            # not due yet
    await tdb[SCHEDULER_STATE].update_one({"_id": auto.JOB}, {"$set": {"last_run_at": utcnow() - timedelta(minutes=31)}})
    assert await auto.run_seo_refresh(tdb) is not None and calls == [1, 1]


async def test_notify_web_skips_without_config_and_posts_secret(monkeypatch):
    assert (await auto.notify_web())["status"] == "skipped"
    s = get_settings()
    monkeypatch.setattr(s, "web_revalidate_url", "https://web.test/api/revalidate")
    monkeypatch.setattr(s, "web_revalidate_secret", "shh")
    seen = {}

    def handler(req: httpx.Request):
        seen["secret"] = req.headers.get("x-revalidate-secret")
        return httpx.Response(200)
    out = await auto.notify_web(httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    assert out == {"status": "ok", "http": 200} and seen["secret"] == "shh"


async def test_public_headline_and_keywords_endpoints(tclient, tdb):
    now = utcnow()
    await ing.ingest(tdb, [raw("Alpha", urls=("1",))], "r1", now)
    await auto.refresh_keywords(tdb, now)
    hid = ing.headline_id("https://n.test/Alpha/1")
    r = await tclient.get(f"/api/public/v1/headlines/{hid}")
    assert r.status_code == 200 and r.json()["title"] == "Story 1" and r.json()["topic"]["keyword"] == "Alpha"
    assert (await tclient.get("/api/public/v1/headlines/" + "0" * 24)).status_code == 404
    k = await tclient.get("/api/public/v1/seo/keywords")
    assert k.status_code == 200 and k.json()["items"][0]["keyword"] == "Alpha"
