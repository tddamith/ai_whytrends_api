"""Social distribution · Calendar API. Fixed clock (Sun 13 Dec 2026, 14:05 UTC) and faked platforms: nothing is posted for real."""
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.core.config import get_settings
from app.core.database import (API_KEYS, DIST_ACCOUNTS, DIST_QUEUE, DIST_SENDS, RESEARCH_REPORTS, SEO_ARTICLES, TOPICS, TREND_KEYWORDS)
from app.modules.admin_auth import service as admin_auth
from app.modules.auth.service import hash_key
from app.modules.distribution import articles, calendar, crypto, providers, queue

URL = "/api/v1/distribution/calendar"
KEY = "wt_cal"
T0 = datetime(2026, 12, 13, 14, 5, tzinfo=timezone.utc)
FLOOD, OPENAI = "a" * 24, "c" * 24
DEC = {"start": "2026-12-01", "end": "2026-12-31"}


class Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now


class Platforms:
    def __init__(self):
        self.posts, self.x_status = [], 201

    def __call__(self, req: httpx.Request) -> httpx.Response:
        u = req.url
        if u.host == "graph.facebook.com" and u.path.endswith("/feed"):
            self.posts.append("facebook")
            return httpx.Response(200, json={"id": f"fb_{len(self.posts)}"})
        if u.host == "api.x.com" and u.path == "/2/tweets":
            if self.x_status != 201:
                return httpx.Response(self.x_status, json={"title": "Service Unavailable"})
            self.posts.append("x")
            return httpx.Response(201, json={"data": {"id": f"tw{len(self.posts)}"}})
        return httpx.Response(404, json={"error": f"unexpected {u}"})


@pytest.fixture
async def c(tclient, monkeypatch):
    s = get_settings()
    for name, value in {"admin_email": "owner@example.com", "admin_totp_secret": "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", "auth_secret": "a" * 32,
                        "auth_log_codes": True, "distribution_token_key": "k" * 40, "distribution_site_url": "https://site.test",
                        "default_countries": ["US", "LK"]}.items():
        monkeypatch.setattr(s, name, value)
    clock = Clock()
    for mod in (queue, articles, calendar):
        monkeypatch.setattr(mod, "utcnow", clock)
    fake = Platforms()
    monkeypatch.setattr(providers, "_transport", httpx.MockTransport(fake))
    db = tclient.db
    await db[API_KEYS].insert_one({"name": "web", "key_hash": hash_key(KEY), "scopes": ["distribution:queue", "distribution:articles"]})
    session = await admin_auth._issue(db, "session", 3600)
    for _id, slug, headline, geo in ((FLOOD, "kala-oya-flood", "Minor flood warning for the Kala Oya basin", "LK"),
                                     (OPENAI, "openai-slowdown", "OpenAI’s chief scientist has an AI slowdown plan", "US")):
        await db[SEO_ARTICLES].insert_one({"_id": _id, "slug": slug, "geo": geo, "research_id": f"r-{slug}", "publication": {"state": "published"},
                                           "live": {"slug": slug, "published_at": T0 - timedelta(hours=1), "content": {"headline": headline, "category": "News"}}})
    for _id, platform, name, ws in (("fb_lk", "facebook", "BuzzWhy Sri Lanka", "Sri Lanka"), ("x_ww", "x", "@buzzwhy", "Worldwide")):
        await db[DIST_ACCOUNTS].insert_one({"_id": _id, "platform": platform, "external_id": f"e-{_id}", "name": name, "kind": platform, "workspace": ws,
                                            "access_token": crypto.seal("tok"), "refresh_token": None, "expires_at": None, "revoked": False})

    async def call(method, path="", **kw):
        return await tclient.request(method, URL + path, headers={"X-API-Key": KEY, "X-Admin-Session": session}, **kw)

    call.db, call.clock, call.fake, call.client = db, clock, fake, tclient
    return call


async def view(c, **params):
    r = await c("GET", params={**DEC, **params})
    assert r.status_code == 200, r.text
    return r.json()


async def schedule(c, article, at, accounts=None):
    return await articles.share(c.db, [article], accounts, datetime.fromisoformat(at))


def ids(page, **match):
    return [p["id"] for p in page["posts"] if all(p[k] == v for k, v in match.items())]


# ------------------------------------------------------------------ access + view

async def test_needs_queue_scope_and_admin_session(c):
    assert (await c.client.get(URL, params=DEC)).status_code == 401
    other = "wt_other"
    await c.db[API_KEYS].insert_one({"name": "o", "key_hash": hash_key(other), "scopes": ["distribution:articles"]})
    assert (await c.client.get(URL, params=DEC, headers={"X-API-Key": other})).status_code == 403


async def test_empty_month_has_a_row_per_day(c):
    page = await view(c)
    assert page["posts"] == [] and len(page["days"]) == 31 and page["days"][0] == {"date": "2026-12-01", "total": 0, "published": 0, "scheduled": 0, "failed": 0}
    assert page["today"] == "2026-12-13" and page["range"]["tz"] == "UTC"


async def test_shows_published_scheduled_failed_and_hides_cancelled(c):
    await articles.share(c.db, [FLOOD])                                       # published now on facebook + x
    c.fake.x_status = 503
    await articles.share(c.db, [OPENAI])                                      # facebook published, x fails
    c.fake.x_status = 201
    await schedule(c, FLOOD, "2026-12-14T09:00:00+00:00")                     # nothing: both accounts already have it
    await schedule(c, OPENAI, "2026-12-15T09:00:00+00:00")                    # only x again (it failed, so it may retry)
    page = await view(c)
    got = sorted((p["day"], p["platform"], p["status"], p["movable"]) for p in page["posts"])
    assert got == [("2026-12-13", "facebook", "published", False), ("2026-12-13", "facebook", "published", False), ("2026-12-13", "x", "failed", False),
                   ("2026-12-13", "x", "published", False), ("2026-12-15", "x", "scheduled", True)]
    day13 = next(d for d in page["days"] if d["date"] == "2026-12-13")
    assert (day13["published"], day13["failed"], day13["total"]) == (3, 1, 4)
    assert page["totals"] == {"published": 3, "failed": 1, "scheduled": 1}
    post = next(p for p in page["posts"] if p["status"] == "scheduled")
    assert post["article"]["headline"].startswith("OpenAI") and post["source"] == "manual" and post["account_name"] == "@buzzwhy"
    assert (await c("DELETE", f"/posts/{post['id']}")).json() == {"status": "ok"}
    assert ids(await view(c), status="scheduled") == []


async def test_days_follow_the_admins_time_zone(c):
    await schedule(c, OPENAI, "2026-12-14T20:00:00+00:00")                    # 01:30 on the 15th in Colombo (+05:30)
    assert (await view(c))["posts"][0]["day"] == "2026-12-14"
    colombo = await view(c, tz="Asia/Colombo")
    assert colombo["posts"][0]["day"] == "2026-12-15" and colombo["range"]["from"] == "2026-12-01T00:00:00+05:30"


async def test_platform_filter_and_range_checks(c):
    await articles.share(c.db, [FLOOD])
    assert {p["platform"] for p in (await view(c, platform="x"))["posts"]} == {"x"}
    week = await view(c, start="2026-12-07", end="2026-12-13")
    assert len(week["days"]) == 7 and len(week["posts"]) == 2
    assert len((await view(c, start="2026-12-14", end="2026-12-20"))["posts"]) == 0
    for bad in ({"start": "2026-12-10", "end": "2026-12-01"}, {"start": "2026-01-01", "end": "2026-12-31"}, {**DEC, "tz": "Mars/Base"}, {**DEC, "platform": "myspace"}):
        assert (await c("GET", params=bad)).status_code == 422


async def test_autopilot_posts_appear_and_show_held_while_paused(c):
    await c.db[RESEARCH_REPORTS].insert_one({"_id": "r-kala-oya-flood", "trend_id": "t1"})
    await c.db[TOPICS].insert_one({"_id": "t1", "growth_pct": 900.0})
    await c.db[TREND_KEYWORDS].insert_one({"_id": "flood", "keyword": "Kala Oya flood", "countries": ["LK"], "max_traffic": 20000, "traffic_label": "20K+",
                                           "topic_ids": ["t1"], "headline_count": 3, "first_seen": T0, "last_seen": T0, "active": True, "rank_score": 1})
    await queue.rebuild(c.db)
    page = await view(c)
    assert [(p["platform"], p["status"], p["source"], p["keyword"]) for p in page["posts"]] == [
        ("facebook", "scheduled", "autopilot", "Kala Oya flood"), ("x", "scheduled", "autopilot", "Kala Oya flood")]
    c.clock.now = T0 + timedelta(minutes=16)                                  # 14:21: facebook (14:20) is due, x (14:25) not yet; paused
    assert [p["status"] for p in (await view(c))["posts"]] == ["held", "scheduled"]


# ------------------------------------------------------------------ reschedule

async def test_drag_to_another_day_keeps_the_local_time(c):
    await schedule(c, OPENAI, "2026-12-14T09:00:00+05:30")
    post = (await view(c, tz="Asia/Colombo"))["posts"][0]
    r = await c("PATCH", f"/posts/{post['id']}", json={"date": "2026-12-16", "tz": "Asia/Colombo"})
    assert r.status_code == 200, r.text
    moved = r.json()["post"]
    assert moved["at"] == "2026-12-16T03:30:00+00:00" and moved["day"] == "2026-12-16" and moved["status"] == "scheduled"


async def test_move_to_an_exact_time_and_refusals(c):
    await schedule(c, OPENAI, "2026-12-14T09:00:00+00:00")
    pid = (await view(c))["posts"][0]["id"]
    assert (await c("PATCH", f"/posts/{pid}", json={"at": "2026-12-20T18:45:00Z"})).json()["post"]["at"] == "2026-12-20T18:45:00+00:00"
    assert (await c("PATCH", f"/posts/{pid}", json={"at": "2026-12-01T09:00:00Z"})).status_code == 422          # past
    assert (await c("PATCH", f"/posts/{pid}", json={"at": "2026-12-20T18:45:00"})).status_code == 422           # no timezone
    assert (await c("PATCH", f"/posts/{pid}", json={})).status_code == 422                                      # neither
    assert (await c("PATCH", f"/posts/{pid}", json={"date": "2026-12-20", "at": "2026-12-20T18:45:00Z"})).status_code == 422
    assert (await c("PATCH", "/posts/abc123", json={"date": "2026-12-20"})).status_code == 404
    await articles.share(c.db, [FLOOD])
    published = ids(await view(c), status="published")[0]
    assert (await c("PATCH", f"/posts/{published}", json={"date": "2026-12-20"})).status_code == 409
    assert (await c("DELETE", f"/posts/{published}")).status_code == 409


async def test_moving_an_autopilot_post_makes_it_hand_scheduled_and_safe_from_rebuilds(c):
    await c.db[RESEARCH_REPORTS].insert_one({"_id": "r-kala-oya-flood", "trend_id": "t1"})
    await c.db[TREND_KEYWORDS].insert_one({"_id": "flood", "keyword": "Kala Oya flood", "countries": ["LK"], "max_traffic": 20000, "traffic_label": "20K+",
                                           "topic_ids": ["t1"], "headline_count": 3, "first_seen": T0, "last_seen": T0, "active": True, "rank_score": 1})
    await queue.rebuild(c.db)
    fb, x = (await view(c))["posts"]
    moved = (await c("PATCH", f"/posts/{fb['id']}", json={"date": "2026-12-14"})).json()["post"]
    assert moved["source"] == "manual" and moved["at"] == "2026-12-14T14:20:00+00:00" and moved["item_id"] != fb["item_id"]
    assert await c.db[DIST_QUEUE].count_documents({"_id": fb["item_id"]}) == 1          # x is still on the original slot
    await queue.rebuild(c.db)                                                            # hourly rebuild keeps the moved post
    assert any(p["id"] == fb["id"] and p["at"] == "2026-12-14T14:20:00+00:00" for p in (await view(c))["posts"])
    c.clock.now = datetime(2026, 12, 14, 14, 21, tzinfo=timezone.utc)
    await queue.publish_due(c.db, c.clock.now)                                           # hand-scheduled: goes out even while paused
    assert c.fake.posts == ["facebook"]
    assert (await c.db[DIST_SENDS].find_one({"_id": fb["id"]}))["status"] == "published"


async def test_cancel_stops_the_post(c):
    await schedule(c, OPENAI, "2026-12-14T09:00:00+00:00", ["x_ww"])
    pid = (await view(c))["posts"][0]["id"]
    assert (await c("DELETE", f"/posts/{pid}")).status_code == 200
    assert (await c("DELETE", f"/posts/{pid}")).status_code == 404                     # already cancelled: no longer on the calendar
    c.clock.now = datetime(2026, 12, 14, 9, 1, tzinfo=timezone.utc)
    await queue.publish_due(c.db, c.clock.now)
    assert c.fake.posts == []
