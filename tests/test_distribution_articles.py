"""Social distribution · Article distribution API. Fixed clock and faked platforms: no real network, nothing is posted."""
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.core.config import get_settings
from app.core.database import API_KEYS, DIST_ACCOUNTS, DIST_SENDS, RESEARCH_REPORTS, SEO_ARTICLES, TREND_KEYWORDS
from app.modules.admin_auth import service as admin_auth
from app.modules.auth.service import hash_key
from app.modules.distribution import articles, crypto, providers, queue

URL = "/api/v1/distribution/articles"
KEY = "wt_articles"
T0 = datetime(2026, 12, 13, 14, 5, tzinfo=timezone.utc)
FLOOD, CYCLONE, OPENAI, GTA = "a" * 24, "b" * 24, "c" * 24, "d" * 24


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
        if u.host == "graph.facebook.com" and u.path.endswith("/media"):
            return httpx.Response(200, json={"id": "container_1"})
        if u.host == "graph.facebook.com" and u.path.endswith("/media_publish"):
            self.posts.append("instagram")
            return httpx.Response(200, json={"id": "ig_media_1"})
        if u.host == "api.x.com" and u.path == "/2/tweets":
            if self.x_status != 201:
                return httpx.Response(self.x_status, json={"title": "Service Unavailable"})
            self.posts.append("x")
            return httpx.Response(201, json={"data": {"id": f"tw{len(self.posts)}"}})
        return httpx.Response(404, json={"error": f"unexpected {u}"})


async def published(db, _id, slug, headline, geo, category, hours_ago, image=None, state="published"):
    await db[SEO_ARTICLES].insert_one({"_id": _id, "slug": slug, "geo": geo, "language": "en", "publication": {"state": state},
                                       "live": None if state != "published" else {"slug": slug, "published_at": T0 - timedelta(hours=hours_ago), "content": {
                                           "headline": headline, "excerpt": "…", "category": category,
                                           "featured_image": {"url": image} if image else None}}})


async def account(db, _id, platform, name, workspace, revoked=False):
    await db[DIST_ACCOUNTS].insert_one({"_id": _id, "platform": platform, "external_id": f"ext-{_id}", "name": name, "kind": platform,
                                        "workspace": workspace, "access_token": crypto.seal(f"tok-{_id}"), "refresh_token": None,
                                        "expires_at": None, "revoked": revoked})


@pytest.fixture
async def a(tclient, monkeypatch):
    s = get_settings()
    for name, value in {"admin_email": "owner@example.com", "admin_totp_secret": "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", "auth_secret": "a" * 32,
                        "auth_log_codes": True, "distribution_token_key": "k" * 40, "distribution_site_url": "https://site.test",
                        "default_countries": ["US", "GB", "LK"]}.items():
        monkeypatch.setattr(s, name, value)
    clock = Clock()
    monkeypatch.setattr(queue, "utcnow", clock)
    monkeypatch.setattr(articles, "utcnow", clock)
    fake = Platforms()
    monkeypatch.setattr(providers, "_transport", httpx.MockTransport(fake))
    db = tclient.db
    await db[API_KEYS].insert_one({"name": "web", "key_hash": hash_key(KEY), "scopes": ["distribution:articles", "distribution:queue"]})
    session = await admin_auth._issue(db, "session", 3600)
    await published(db, FLOOD, "kala-oya-flood", "Minor flood warning for the Kala Oya basin", "LK", "Weather", 2)
    await published(db, CYCLONE, "cyclone-sri-lanka", "Depression near Sri Lanka likely to intensify", "LK", "Weather", 4, image="https://img.test/c.jpg")
    await published(db, OPENAI, "openai-slowdown", "OpenAI’s chief scientist has an AI slowdown plan", "US", "Technology", 1)
    await published(db, GTA, "gta-draft", "Draft only", "US", "Gaming", 0, state="draft")
    await account(db, "fb_lk", "facebook", "BuzzWhy Sri Lanka", "Sri Lanka")
    await account(db, "x_ww", "x", "@buzzwhy", "Worldwide")
    await account(db, "ig_ww", "instagram", "@getbuzzwhy", "Worldwide")
    await account(db, "pin_us", "pinterest", "BuzzWhy", "USA", revoked=True)

    async def call(method, path="", session_token=None, **kw):
        headers = {"X-API-Key": KEY, "X-Admin-Session": session if session_token is None else session_token}
        return await tclient.request(method, URL + path, headers=headers, **kw)

    call.db, call.clock, call.fake, call.client = db, clock, fake, tclient
    return call


async def listing(a, **params):
    r = await a("GET", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def by_id(page):
    return {i["id"]: i for i in page["items"]}


# ------------------------------------------------------------------ access + list

async def test_needs_scope_and_admin_session(a):
    assert (await a.client.get(URL)).status_code == 401
    assert (await a("GET", session_token="nope")).status_code == 401


async def test_lists_published_articles_newest_first_with_share_state(a):
    page = await listing(a)
    assert [i["headline"] for i in page["items"]] == ["OpenAI’s chief scientist has an AI slowdown plan",
                                                       "Minor flood warning for the Kala Oya basin", "Depression near Sri Lanka likely to intensify"]
    flood = by_id(page)[FLOOD]
    assert flood["url"] == "https://site.test/news/kala-oya-flood" and flood["country_name"] == "Sri Lanka" and flood["category"] == "Weather"
    assert flood["status"] == "not_shared" and flood["accounts"] == []
    assert flood["available"] == 2                                            # facebook + x; Instagram needs an image; Pinterest needs reconnecting
    assert by_id(page)[CYCLONE]["available"] == 3                            # has an image, so Instagram can take it
    assert page["counts"]["not_shared"] == 3 and page["accounts_available"] == 3
    assert page["filters"]["countries"] == [{"code": "LK", "name": "Sri Lanka"}, {"code": "US", "name": "United States"}]
    assert page["filters"]["categories"] == ["Technology", "Weather"] and page["synced_at"] == "2026-12-13T14:05:00+00:00"


async def test_filters_search_and_paging(a):
    assert [i["id"] for i in (await listing(a, country="LK"))["items"]] == [FLOOD, CYCLONE]
    assert [i["id"] for i in (await listing(a, category="Technology"))["items"]] == [OPENAI]
    assert [i["id"] for i in (await listing(a, q="cyclone"))["items"]] == [] and [i["id"] for i in (await listing(a, q="kala oya"))["items"]] == [FLOOD]
    page = await listing(a, limit=1, offset=1)
    assert page["total"] == 3 and [i["id"] for i in page["items"]] == [FLOOD]
    assert (await a("GET", params={"country": "Sri Lanka"})).status_code == 422
    assert (await a("GET", params={"status": "nope"})).status_code == 422


# ------------------------------------------------------------------ share now

async def test_share_now_posts_straight_away_and_skips_what_cannot_go(a):
    body = (await a("POST", "/share", json={"article_ids": [FLOOD]})).json()
    assert body["sent"] == {"published": 2, "failed": 0} and a.fake.posts == ["facebook", "x"]
    (res,) = body["results"]
    assert [(q["platform"], q["status"]) for q in res["queued"]] == [("facebook", "published"), ("x", "published")]
    assert res["queued"][1]["post_url"].startswith("https://x.com/i/web/status/")
    assert [s["reason"] for s in res["skipped"]] == ["Instagram needs an image and this article has none."]
    row = by_id(await listing(a))[FLOOD]
    assert row["status"] == "published" and row["available"] == 0 and {x["platform"] for x in row["accounts"]} == {"facebook", "x"}


async def test_an_article_is_never_sent_twice_to_the_same_account(a):
    await a("POST", "/share", json={"article_ids": [FLOOD]})
    again = (await a("POST", "/share", json={"article_ids": [FLOOD]})).json()
    assert again["results"][0]["status"] == "nothing_to_send" and a.fake.posts == ["facebook", "x"]
    assert {s["reason"] for s in again["results"][0]["skipped"]} >= {"Already shared to this account."}


async def test_share_to_chosen_accounts_gives_partly_shared(a):
    body = (await a("POST", "/share", json={"article_ids": [CYCLONE], "account_ids": ["ig_ww", "pin_us"]})).json()
    res = body["results"][0]
    assert [(q["platform"], q["status"]) for q in res["queued"]] == [("instagram", "published")]
    assert res["skipped"] == [{"account_id": "pin_us", "reason": "Account not found or needs reconnecting."}]
    row = by_id(await listing(a, status="partly_shared"))[CYCLONE]
    assert row["available"] == 2


async def test_bulk_share_reports_each_article(a):
    body = (await a("POST", "/share", json={"article_ids": [FLOOD, OPENAI, GTA, FLOOD]})).json()
    assert [r["status"] for r in body["results"]] == ["queued", "queued", "not_found"]   # duplicates removed, drafts refused
    assert body["sent"]["published"] == 4


async def test_platform_failure_is_shown_and_can_be_retried(a):
    a.fake.x_status = 503
    body = (await a("POST", "/share", json={"article_ids": [OPENAI]})).json()
    assert body["sent"] == {"published": 1, "failed": 1}
    row = by_id(await listing(a))[OPENAI]
    assert row["status"] == "partly_shared" and [x["error"] for x in row["accounts"] if x["platform"] == "x"][0]
    a.fake.x_status = 201
    retry = (await a("POST", "/share", json={"article_ids": [OPENAI], "account_ids": ["x_ww"]})).json()
    assert retry["sent"] == {"published": 1, "failed": 0}
    assert by_id(await listing(a))[OPENAI]["status"] == "published"


# ------------------------------------------------------------------ schedule

async def test_schedule_waits_then_goes_out_even_while_the_autopilot_is_paused(a):
    body = (await a("POST", "/share", json={"article_ids": [FLOOD], "at": "2026-12-13T15:30:00Z"})).json()
    assert body["sent"] is None and body["scheduled_for"] == "2026-12-13T15:30:00+00:00" and a.fake.posts == []
    assert by_id(await listing(a))[FLOOD]["status"] == "scheduled"
    await queue.rebuild(a.db, "hourly")                                       # autopilot rebuild must not drop hand shares
    assert await a.db[DIST_SENDS].count_documents({"article_id": FLOOD, "status": "queued"}) == 2
    queue_page = (await a.client.get("/api/v1/distribution/queue", headers={"X-API-Key": KEY, "X-Admin-Session": (await admin_auth._issue(a.db, "session", 60))})).json()
    assert all(h["items"] == [] for h in queue_page["hours"])               # hand shares are not shown as autopilot slots
    a.clock.now = T0 + timedelta(hours=1, minutes=30)
    assert (await queue.get_config(a.db))["paused"] is True
    res = await queue.publish_due(a.db, a.clock.now)
    assert res["published"] == 2 and a.fake.posts == ["facebook", "x"]
    assert by_id(await listing(a))[FLOOD]["status"] == "published"


async def test_schedule_needs_a_timezone(a):
    assert (await a("POST", "/share", json={"article_ids": [FLOOD], "at": "2026-12-13T15:30:00"})).status_code == 422
    assert (await a("POST", "/share", json={"article_ids": []})).status_code == 422


# ------------------------------------------------------------------ exclude

async def test_exclude_blocks_sharing_cancels_scheduled_posts_and_the_autopilot(a):
    await a("POST", "/share", json={"article_ids": [FLOOD], "at": "2026-12-13T15:30:00Z"})
    body = (await a("POST", "/exclude", json={"article_ids": [FLOOD, "nope"]})).json()
    assert body == {"updated": [FLOOD], "not_found": ["nope"], "cancelled": 2}
    row = by_id(await listing(a, status="excluded"))[FLOOD]
    assert row["excluded"] is True and row["available"] == 0
    assert (await a("POST", "/share", json={"article_ids": [FLOOD]})).json()["results"][0]["status"] == "excluded"
    # the autopilot treats it as if there were no article for the keyword
    await a.db[RESEARCH_REPORTS].insert_one({"_id": "r1", "trend_id": "t1"})
    await a.db[SEO_ARTICLES].update_one({"_id": FLOOD}, {"$set": {"research_id": "r1"}})
    await a.db[TREND_KEYWORDS].insert_one({"_id": "flood", "keyword": "Kala Oya flood", "countries": ["LK"], "max_traffic": 20000, "topic_ids": ["t1"],
                                           "headline_count": 3, "first_seen": T0, "last_seen": T0, "active": True, "rank_score": 1})
    run = await queue.rebuild(a.db, "manual")
    assert run["queued"] == 0 and run["skipped"][0]["reason"] == "No matching published story yet."
    await a("POST", "/exclude", json={"article_ids": [FLOOD], "excluded": False})
    assert (await queue.rebuild(a.db, "manual"))["queued"] == 1


# ------------------------------------------------------------------ preview

async def test_preview_shows_the_exact_text_per_account(a):
    body = (await a("GET", f"/{FLOOD}/preview")).json()
    p = {x["platform"]: x for x in body["previews"]}
    # no keyword on this article: the title, and the link where the platform shows no link card (X)
    assert p["x"]["text"] == ("Minor flood warning for the Kala Oya basin\n\n"
                              "https://site.test/news/kala-oya-flood?utm_source=x&utm_medium=social&utm_campaign=autopilot")
    assert p["x"]["limit"] == 280 and p["x"]["can_send"] and not p["x"]["link_attached"]
    assert p["facebook"]["text"] == "Minor flood warning for the Kala Oya basin" and p["facebook"]["link_attached"]
    assert p["instagram"]["can_send"] is False and "needs an image" in p["instagram"]["reason"]
    assert p["pinterest"]["reason"] == "Account needs reconnecting."
    await a("POST", "/share", json={"article_ids": [FLOOD]})
    p = {x["platform"]: x for x in (await a("GET", f"/{FLOOD}/preview")).json()["previews"]}
    assert p["x"]["reason"] == "Already shared to this account."
    assert (await a("GET", f"/{GTA}/preview")).status_code == 404


async def test_long_headlines_are_cut_to_fit_x(a):
    long = "Breaking " * 60
    await a.db[SEO_ARTICLES].update_one({"_id": FLOOD}, {"$set": {"live.content.headline": long}})
    x = [p for p in (await a("GET", f"/{FLOOD}/preview")).json()["previews"] if p["platform"] == "x"][0]
    headline = x["text"].split("\n\n")[0]
    assert headline.endswith("…") and len(x["text"]) - len(x["link"]) + 23 <= 280      # X counts the link as 23
