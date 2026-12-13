"""Social distribution · Overview API. Reuses the queue tests' world: fixed clock (14:05 UTC), faked platforms, nothing really posted."""
from datetime import timedelta

from app.core.database import DIST_ACCOUNTS, DIST_SETTINGS
from app.modules.distribution import queue
from tests.test_distribution_queue import KEY, T0, built, q  # noqa: F401  (q is the shared fixture)

URL = "/api/v1/distribution/overview"


async def get(q, session_token=None):  # noqa: F811
    headers = {"X-API-Key": KEY}
    if session_token is not False:
        headers["X-Admin-Session"] = session_token or (await _session(q))
    return await q.client.get(URL, headers=headers)


async def _session(q):  # noqa: F811
    # the fixture's call() closes over its own session; reuse it through a harmless request
    r = await q("GET")
    return r.request.headers["X-Admin-Session"]


async def test_needs_scope_and_admin_session(q):  # noqa: F811
    assert (await q.client.get(URL)).status_code == 401
    assert (await get(q, session_token="nope")).status_code == 401
    assert (await get(q)).status_code == 200


async def test_fresh_install_shows_setup_progress_and_empty_numbers(q):  # noqa: F811
    o = (await get(q)).json()
    assert o["autopilot"]["paused"] is True
    s = o["setup"]
    assert s["accounts_connected"] == 3 and s["routed_accounts"] == 1              # BuzzWhy Sri Lanka is tied to a country
    assert s["countries_chosen"] is False and s["rules_saved"] is False and s["autopilot_on"] is False
    assert s["countries_on"] == ["United States", "United Kingdom", "Sri Lanka", "Worldwide"]
    k = o["kpis"]
    assert (k["articles_7d"], k["scheduled"], k["published_7d"], k["failed_7d"], k["success_rate"]) == (0, 0, 0, 0, None)
    assert o["upcoming"] == [] and o["activity"] == []
    assert [p["platform"] for p in o["platforms"]][:3] == ["facebook", "instagram", "x"]
    assert {p["platform"]: p["accounts"] for p in o["platforms"]}["facebook"] == 1


async def test_queue_shows_up_as_upcoming_and_scheduled(q):  # noqa: F811
    await built(q)
    o = (await get(q)).json()
    assert [u["keyword"] for u in o["upcoming"]] == ["Kala Oya flood", "Sam Altman", "Cyberpunk 2077"]
    first = o["upcoming"][0]
    assert first["platforms"] == ["facebook", "x"] and first["state"] == "paused" and first["country_name"] == "Sri Lanka"
    assert first["article"]["slug"] == "kala-oya-flood" and first["slot_at"].startswith("2026-12-13T14:20")
    assert o["kpis"]["scheduled"] >= 3 and o["kpis"]["next_at"].startswith("2026-12-13T14:20")


async def test_published_and_failed_sends_feed_kpis_activity_and_platforms(q):  # noqa: F811
    await built(q)
    await q("POST", "/pause", json={"paused": False})
    q.fake.x_status = 401
    q.clock.now = T0 + timedelta(minutes=21)
    await queue.publish_due(q.db, q.clock.now)
    o = (await get(q)).json()
    k = o["kpis"]
    assert (k["articles_7d"], k["published_7d"], k["failed_7d"], k["success_rate"]) == (1, 1, 1, 50.0)
    assert {(a["platform"], a["status"]) for a in o["activity"]} == {("x", "failed"), ("facebook", "published")}
    assert o["activity"][0]["headline"] == "Minor flood warning for the Kala Oya basin"
    per = {p["platform"]: p for p in o["platforms"]}
    assert (per["facebook"]["published_7d"], per["x"]["failed_7d"]) == (1, 1)
    # x was flagged when the platform refused the token: it needs attention and leaves the account count
    assert [(a["platform"], a["status"]) for a in o["accounts"]["attention"]] == [("x", "reconnect_needed")]
    assert per["x"]["accounts"] == 0 and o["setup"]["autopilot_on"] is True
    assert "Kala Oya flood" not in [u["keyword"] for u in o["upcoming"]]               # already going out


async def test_saved_choices_complete_the_setup_steps(q):  # noqa: F811
    await q("PUT", "/countries/GB", json={"on": False})
    await q("PUT", "/rules", json={"per_hour": 2})
    o = (await get(q)).json()["setup"]
    assert o["countries_chosen"] is True and "United Kingdom" not in o["countries_on"]
    assert o["rules_saved"] is True and o["rules"]["per_hour"] == 2
    assert await q.db[DIST_SETTINGS].find_one({"_id": "queue"})


async def test_queued_posts_on_an_account_that_needs_attention_are_counted(q):  # noqa: F811
    await built(q)
    await q.db[DIST_ACCOUNTS].update_one({"_id": "x_ww"}, {"$set": {"revoked": True}})
    o = (await get(q)).json()["accounts"]
    assert o["attention"][0]["name"] == "@buzzwhy" and o["queued_affected"] == 3
