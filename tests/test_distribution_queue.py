"""Social distribution · Publishing queue API. Fixed clock (14:05 UTC) and faked platforms: no real network, nothing is posted."""
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.core.config import get_settings
from app.core.database import (API_KEYS, DIST_ACCOUNTS, DIST_QUEUE, DIST_SENDS, DIST_SETTINGS, RESEARCH_REPORTS, SEO_ARTICLES, TOPICS, TREND_KEYWORDS)
from app.modules.admin_auth import service as admin_auth
from app.modules.auth.service import hash_key
from app.modules.distribution import crypto, providers, queue

URL = "/api/v1/distribution/queue"
KEY = "wt_queue"
T0 = datetime(2026, 12, 13, 14, 5, tzinfo=timezone.utc)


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
            self.posts.append(("facebook", req.content.decode()))
            return httpx.Response(200, json={"id": "page_post_1"})
        if u.host == "api.x.com" and u.path == "/2/tweets":
            self.posts.append(("x", req.content.decode()))
            if self.x_status == 401:
                return httpx.Response(401, json={"title": "Unauthorized"})
            return httpx.Response(201, json={"data": {"id": "tw1", "text": "…"}})
        return httpx.Response(404, json={"error": f"unexpected {u}"})


def kw(_id, keyword, country, traffic, *, age_h=1.0, headlines=2, topic=None):
    return {"_id": _id, "keyword": keyword, "slug": _id, "countries": [country], "max_traffic": traffic, "traffic_label": f"{traffic // 1000}K+",
            "topic_ids": [topic or f"t-{_id}"], "headline_count": headlines, "first_seen": T0 - timedelta(hours=age_h), "last_seen": T0,
            "active": True, "rank_score": traffic}


async def article(db, keyword_id, slug, headline, image=None):
    await db[RESEARCH_REPORTS].insert_one({"_id": f"r-{keyword_id}", "trend_id": f"t-{keyword_id}"})
    await db[SEO_ARTICLES].insert_one({"_id": f"a-{keyword_id}", "slug": slug, "research_id": f"r-{keyword_id}", "publication": {"state": "published"},
                                       "live": {"slug": slug, "published_at": T0 - timedelta(hours=1),
                                                "content": {"headline": headline, "featured_image": {"url": image} if image else None}}})


async def account(db, _id, platform, name, workspace):
    await db[DIST_ACCOUNTS].insert_one({"_id": _id, "platform": platform, "external_id": f"ext-{_id}", "name": name, "kind": platform,
                                        "workspace": workspace, "access_token": crypto.seal(f"tok-{_id}"), "refresh_token": None,
                                        "expires_at": None, "revoked": False})


@pytest.fixture
async def q(tclient, monkeypatch):
    s = get_settings()
    for name, value in {"admin_email": "owner@example.com", "admin_totp_secret": "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", "auth_secret": "a" * 32,
                        "auth_log_codes": True, "distribution_token_key": "k" * 40, "distribution_site_url": "https://site.test",
                        "default_countries": ["US", "GB", "LK"]}.items():
        monkeypatch.setattr(s, name, value)
    clock = Clock()
    monkeypatch.setattr(queue, "utcnow", clock)
    fake = Platforms()
    monkeypatch.setattr(providers, "_transport", httpx.MockTransport(fake))
    db = tclient.db
    await db[API_KEYS].insert_one({"name": "web", "key_hash": hash_key(KEY), "scopes": ["distribution:queue"]})
    session = await admin_auth._issue(db, "session", 3600)

    # Sri Lanka flood (big, fresh, growing), US tech (medium), a keyword with no article, a weak one, a UK one
    await db[TREND_KEYWORDS].insert_many([
        kw("flood", "Kala Oya flood", "LK", 20000, age_h=1), kw("ai", "Sam Altman", "US", 2000, age_h=3),
        kw("wedding", "Wedding", "US", 5000), kw("knicks", "Knicks vs Spurs", "US", 200, age_h=20, headlines=0),
        kw("cyber", "Cyberpunk 2077", "GB", 10000)])
    await db[DIST_SETTINGS].insert_one({"_id": "queue", "source": "keywords"})   # these tests cover the scored keyword list
    await db[TOPICS].insert_many([{"_id": "t-flood", "growth_pct": 1200.0}, {"_id": "t-ai", "growth_pct": 650.0}, {"_id": "t-knicks", "growth_pct": None}])
    await article(db, "flood", "kala-oya-flood", "Minor flood warning for the Kala Oya basin")
    await article(db, "ai", "openai-slowdown", "OpenAI’s chief scientist has an AI slowdown plan")
    await article(db, "knicks", "knicks-spurs", "Knicks beat Spurs")
    await article(db, "cyber", "cyberpunk-2027", "New Cyberpunk 2077 game confirmed for 2027")
    await account(db, "fb_lk", "facebook", "BuzzWhy Sri Lanka", "Sri Lanka")
    await account(db, "x_ww", "x", "@buzzwhy", "Worldwide")
    await account(db, "ig_ww", "instagram", "@getbuzzwhy", "Worldwide")

    async def call(method, path="", session_token=None, **kw_):
        headers = {"X-API-Key": KEY, "X-Admin-Session": session if session_token is None else session_token}
        r = await tclient.request(method, URL + path, headers=headers, **kw_)
        return r

    call.db, call.clock, call.fake, call.client = db, clock, fake, tclient
    return call


def rows(page):
    return [r for h in page["hours"] for r in h["items"]]


async def built(q):
    r = await q("POST", "/rebuild")
    assert r.status_code == 200, r.text
    return r.json()


# ------------------------------------------------------------------ access + empty

async def test_needs_scope_and_admin_session(q):
    assert (await q.client.get(URL)).status_code == 401
    assert (await q("GET", session_token="nope")).status_code == 401
    assert (await q("GET")).status_code == 200


async def test_starts_paused_with_country_chips_and_three_empty_hours(q):
    page = (await q("GET")).json()
    assert page["autopilot"]["paused"] is True and page["autopilot"]["site_url_set"] is True
    assert [h["start"] for h in page["hours"]] == ["2026-12-13T14:00:00+00:00", "2026-12-13T15:00:00+00:00", "2026-12-13T16:00:00+00:00"]
    assert all(h["items"] == [] for h in page["hours"])
    chips = {c["code"]: c for c in page["countries"]}
    assert list(chips) == ["US", "GB", "LK", "WW"] and all(c["on"] for c in chips.values())
    assert [a["name"] for a in chips["LK"]["accounts"]] == ["BuzzWhy Sri Lanka"] and chips["LK"]["trending"] == 1
    assert sorted(a["name"] for a in chips["WW"]["accounts"]) == ["@buzzwhy", "@getbuzzwhy"]


# ------------------------------------------------------------------ ranking

async def test_rebuild_ranks_by_score_into_20_minute_slots(q):
    page = await built(q)
    r = rows(page)
    assert [x["keyword"] for x in r] == ["Kala Oya flood", "Sam Altman", "Cyberpunk 2077"]   # Sam Altman's growth beats Cyberpunk's volume
    assert [x["slot_at"][11:16] for x in r] == ["14:20", "14:40", "15:00"]            # 14:00 already passed at 14:05
    assert [x["rank"] for x in r] == [1, 2, 3] and r[0]["score"] > r[1]["score"] > r[2]["score"]
    assert r[0]["parts"] == {"volume": 86, "growth": 100, "freshness": 100, "coverage": 80}
    assert r[0]["article"]["slug"] == "kala-oya-flood" and r[0]["traffic_label"] == "20K+" and r[0]["country_name"] == "Sri Lanka"
    # Sri Lanka keyword -> the Sri Lanka page + every Worldwide account, 5 minutes apart
    assert [(s["platform"], s["at"][11:16], s["status"]) for s in r[0]["sends"]] == [("facebook", "14:20", "queued"), ("x", "14:25", "queued")]
    assert r[0]["state"] == "paused"
    reasons = {s["keyword"]: s["reason"] for s in page["skipped"]}
    assert reasons["Wedding"] == "No matching published story yet."
    assert reasons["Knicks vs Spurs"].startswith("Below the score threshold of 50")
    assert page["runs"][0]["trigger"] == "manual" and page["runs"][0]["queued"] == 3


async def test_instagram_is_left_out_without_an_image_and_used_with_one(q):
    r = rows(await built(q))[0]
    assert [n["platform"] for n in r["not_sent"]] == ["instagram"] and "needs an image" in r["not_sent"][0]["reason"]
    await q.db[SEO_ARTICLES].update_one({"_id": "a-flood"}, {"$set": {"live.content.featured_image": {"url": "https://img.test/f.jpg"}}})
    r = rows(await built(q))[0]
    assert [s["platform"] for s in r["sends"]] == ["facebook", "instagram", "x"] and r["not_sent"] == []


async def test_country_off_takes_its_keywords_out_and_worldwide_off_drops_worldwide_accounts(q):
    await built(q)
    page = (await q("PUT", "/countries/GB", json={"on": False})).json()
    assert "Cyberpunk 2077" not in [x["keyword"] for x in rows(page)]
    assert {s["keyword"]: s["reason"] for s in page["skipped"]}["Cyberpunk 2077"] == "United Kingdom is turned off, so this keyword isn’t posted."
    page = (await q("PUT", "/countries/WW", json={"on": False})).json()
    assert [x["keyword"] for x in rows(page)] == ["Kala Oya flood"]                      # US/UK keywords had only Worldwide accounts
    assert [s["platform"] for s in rows(page)[0]["sends"]] == ["facebook"]
    assert (await q("PUT", "/countries/ZZ", json={"on": True})).status_code == 404


async def test_rules_change_the_order_and_are_validated(q):
    await built(q)
    page = (await q("PUT", "/rules", json={"threshold": 80})).json()
    assert [x["keyword"] for x in rows(page)] == ["Kala Oya flood"] and page["rules"]["threshold"] == 80
    assert (await q("PUT", "/rules", json={"weights": {"volume": 50}})).status_code == 422
    assert (await q("PUT", "/rules", json={"per_hour": 0})).status_code == 422


# ------------------------------------------------------------------ skip + pin

async def test_skip_moves_the_next_keyword_up_until_that_hour_ends(q):
    first = rows(await built(q))[0]
    page = (await q("POST", f"/items/{first['id']}/skip")).json()
    assert [x["keyword"] for x in rows(page)] == ["Sam Altman", "Cyberpunk 2077"]
    assert {s["keyword"]: s["reason"] for s in page["skipped"]}["Kala Oya flood"] == "Skipped by you until 15:00 UTC."
    q.clock.now = T0 + timedelta(hours=1)                                                # next hour: it may come back
    assert "Kala Oya flood" in [x["keyword"] for x in rows(await built(q))]
    assert (await q("POST", "/items/nope/skip")).status_code == 404


async def test_pin_puts_a_keyword_first_even_below_the_threshold(q):
    await built(q)
    page = (await q("PUT", "/keywords/knicks/pin", json={"pinned": True})).json()
    assert rows(page)[0]["keyword"] == "Knicks vs Spurs" and rows(page)[0]["pinned"] is True
    page = (await q("PUT", "/keywords/knicks/pin", json={"pinned": False})).json()
    assert "Knicks vs Spurs" not in [x["keyword"] for x in rows(page)]
    assert (await q("PUT", "/keywords/missing/pin", json={"pinned": True})).status_code == 404


# ------------------------------------------------------------------ publishing

async def test_paused_holds_due_posts_and_sends_nothing(q):
    await built(q)
    q.clock.now = T0 + timedelta(minutes=16)                                             # 14:21: the facebook send is due
    assert await queue.publish_due(q.db, q.clock.now) == {"published": 0, "failed": 0, "held": 1}
    r = rows((await q("GET")).json())[0]
    assert [s["status"] for s in r["sends"]] == ["held", "queued"] and r["locked"] is True and q.fake.posts == []


async def test_resume_publishes_due_posts_with_tracking_links(q):
    await built(q)
    assert (await q("POST", "/pause", json={"paused": False})).json()["autopilot"]["paused"] is False
    q.clock.now = T0 + timedelta(minutes=21)                                             # 14:26: facebook 14:20 and x 14:25 due
    assert await queue.publish_due(q.db, q.clock.now) == {"published": 2, "failed": 0, "held": 0, "missed": 0}
    assert [p[0] for p in q.fake.posts] == ["facebook", "x"]
    assert "utm_source%3Dfacebook" in q.fake.posts[0][1] and "site.test%2Fnews%2Fkala-oya-flood" in q.fake.posts[0][1]
    assert "https://site.test/news/kala-oya-flood?utm_source=x" in q.fake.posts[1][1]
    page = (await q("GET")).json()
    r = rows(page)[0]
    assert r["state"] == "posted" and r["sends"][1]["post_url"] == "https://x.com/i/web/status/tw1"
    assert page["autopilot"]["published_today"] == 2
    assert (await q("POST", f"/items/{r['id']}/skip")).status_code == 409             # already out: locked


async def test_rebuild_keeps_started_slots_and_blocks_duplicates(q):
    await built(q)
    await q("POST", "/pause", json={"paused": False})
    q.clock.now = T0 + timedelta(minutes=21)
    await queue.publish_due(q.db, q.clock.now)
    page = await built(q)
    assert rows(page)[0]["keyword"] == "Kala Oya flood" and rows(page)[0]["state"] == "posted"   # stays in place
    assert [x["keyword"] for x in rows(page)].count("Kala Oya flood") == 1
    q.clock.now = T0 + timedelta(hours=1)
    page = await built(q)
    assert "Kala Oya flood" not in [x["keyword"] for x in rows(page)]
    assert {s["keyword"]: s["reason"] for s in page["skipped"]}["Kala Oya flood"] == "Already shared in the last 24 hours. Duplicate blocked."


async def test_withdrawn_access_fails_the_send_and_flags_the_account(q):
    await built(q)
    await q("POST", "/pause", json={"paused": False})
    q.fake.x_status = 401
    q.clock.now = T0 + timedelta(minutes=21)
    assert await queue.publish_due(q.db, q.clock.now) == {"published": 1, "failed": 1, "held": 0, "missed": 0}
    send = await q.db[DIST_SENDS].find_one({"account_id": "x_ww"})
    assert send["status"] == "failed" and "Access was withdrawn" in send["error"]
    assert (await q.db[DIST_ACCOUNTS].find_one({"_id": "x_ww"}))["revoked"] is True
    page = await built(q)                                                                # x no longer gets new posts
    assert all(s["platform"] != "x" for x in rows(page) for s in x["sends"] if x["state"] != "posted")


async def test_posts_held_too_long_are_dropped_not_posted_late(q):
    await built(q)
    q.clock.now = T0 + timedelta(hours=3)
    await queue.set_paused(q.db, False)
    res = await queue.publish_due(q.db, q.clock.now)
    assert res["missed"] >= 2 and res["published"] == 0 and q.fake.posts == []


async def test_scheduler_rebuilds_once_an_hour(q):
    first = await queue.run_autopilot(q.db)
    assert first["rebuilt"] == 3
    assert (await queue.run_autopilot(q.db))["rebuilt"] is None                         # same hour: no rebuild
    q.clock.now = T0 + timedelta(hours=1, minutes=1)
    assert (await queue.run_autopilot(q.db))["rebuilt"] is not None
    assert await q.db[DIST_QUEUE].count_documents({}) >= 3


# ------------------------------------------------------------------ trending stories + preview

async def test_keyword_without_an_article_uses_its_trending_story_page(q):
    from app.core.database import HEADLINES
    from app.modules.distribution.queue import headline_slug
    await q.db[HEADLINES].insert_many([
        {"_id": "a" * 24, "title": "Wedding of the year: what we know", "topic_id": "t-wedding", "last_seen": T0 - timedelta(hours=2)},
        {"_id": "b" * 24, "title": "Wedding photos stun fans", "topic_id": "t-wedding", "image": "https://img.test/w.jpg", "last_seen": T0 - timedelta(hours=3)}])
    page = await built(q)
    row = next(x for x in rows(page) if x["keyword"] == "Wedding")
    # the story with a picture wins, and it links to the website's own page for that headline
    assert row["article"] == {"id": "b" * 24, "slug": "wedding-photos-stun-fans-" + "b" * 24, "headline": "Wedding photos stun fans",
                              "image_url": "https://img.test/w.jpg", "source": "headline"}
    assert headline_slug("c" * 24, "Café — “Top” news!") == "cafe-top-news-" + "c" * 24
    send = await q.db[DIST_SENDS].find_one({"item_id": row["id"]})
    assert send["url"].startswith("https://site.test/news/wedding-photos-stun-fans-" + "b" * 24 + "?utm_source=")
    assert next(x for x in rows(page) if x["keyword"] == "Kala Oya flood")["article"]["source"] == "article"


async def test_without_any_account_the_queue_is_a_preview_that_sends_nothing(q):
    await q.db[DIST_ACCOUNTS].delete_many({})
    page = await built(q)
    assert page["autopilot"]["preview"] is True
    r = rows(page)
    assert [x["keyword"] for x in r][:2] == ["Kala Oya flood", "Sam Altman"] and all(x["preview"] and x["sends"] == [] for x in r)
    assert await q.db[DIST_SENDS].count_documents({}) == 0
    await q("POST", "/pause", json={"paused": False})
    q.clock.now = T0 + timedelta(minutes=45)
    assert await queue.publish_due(q.db, q.clock.now) == {"published": 0, "failed": 0, "held": 0, "missed": 0} and q.fake.posts == []
    # a preview never blocks the real post later
    await account(q.db, "x_new", "x", "@buzzwhy", "Worldwide")
    q.clock.now = T0 + timedelta(hours=1)
    page = await built(q)
    assert page["autopilot"]["preview"] is False and "Kala Oya flood" in [x["keyword"] for x in rows(page)]


async def test_trending_story_comes_from_a_country_that_is_on(q):
    from app.core.database import HEADLINES
    await q.db[TREND_KEYWORDS].update_one({"_id": "wedding"}, {"$set": {"countries": ["US", "GB"]}})
    await q.db[HEADLINES].insert_many([
        {"_id": "d" * 24, "title": "UK wedding story", "topic_id": "t-wedding", "countries": ["GB"], "image": "https://img.test/uk.jpg", "last_seen": T0},
        {"_id": "e" * 24, "title": "US wedding story", "topic_id": "t-wedding", "countries": ["US"], "last_seen": T0 - timedelta(hours=5)}])
    row = next(x for x in rows(await built(q)) if x["keyword"] == "Wedding")
    assert row["article"]["headline"] == "US wedding story"          # US first in the keyword's countries, even without a picture
    await q("PUT", "/countries/US", json={"on": False})
    row = next(x for x in rows(await built(q)) if x["keyword"] == "Wedding")
    assert row["article"]["headline"] == "UK wedding story"


# ------------------------------------------------------------------ posting pace

async def test_gap_from_5_minutes_to_an_hour_sets_the_slots(q):
    page = (await q("PUT", "/rules", json={"gap_minutes": 5, "per_hour": 3})).json()
    assert page["rules"]["gap_minutes"] == 5
    assert [x["slot_at"][11:16] for x in rows(await built(q))][:2] == ["14:10", "15:00"]   # 14:00 and 14:05 already passed at 14:05
    page = (await q("PUT", "/rules", json={"gap_minutes": 60, "per_hour": 1})).json()
    assert [x["slot_at"][11:16] for x in rows(await built(q))] == ["15:00", "16:00"]       # one an hour; 14:00 has passed


async def test_a_pace_that_does_not_fit_in_an_hour_is_refused(q):
    r = await q("PUT", "/rules", json={"gap_minutes": 30})                                 # with the default 3 an hour = 90 minutes
    assert r.status_code == 422 and "at most 2 an hour" in r.json()["detail"]
    assert (await q("PUT", "/rules", json={"gap_minutes": 4})).status_code == 422          # under 5 minutes
    assert (await q("PUT", "/rules", json={"gap_minutes": 61, "per_hour": 1})).status_code == 422
    assert (await q("PUT", "/rules", json={"gap_minutes": 30, "per_hour": 2})).status_code == 200


# ------------------------------------------------------------------ maximum posts per day

async def test_max_posts_per_day_leaves_slots_empty_and_says_why(q):
    page = (await q("PUT", "/rules", json={"max_per_day": 2})).json()                     # 14:05 UTC = 9:05 AM New York: one day
    assert page["rules"]["max_per_day"] == 2
    page = await built(q)
    assert [x["keyword"] for x in rows(page)] == ["Kala Oya flood", "Sam Altman"]
    assert {s["keyword"]: s["reason"] for s in page["skipped"]}["Cyberpunk 2077"] == "Daily limit reached: at most 2 posts a day."
    assert page["autopilot"]["posts_today"] == 2


async def test_posts_already_sent_today_count_and_zero_means_no_limit(q):
    await built(q)
    sam = next(x for x in rows((await q("GET")).json()) if x["keyword"] == "Sam Altman")
    await q("POST", f"/items/{sam['id']}/publish-now", json={"key": "click-cap-1"})      # one story out today
    page = (await q("PUT", "/rules", json={"max_per_day": 1})).json()                     # saving rebuilds
    assert [x["keyword"] for x in rows(page)] == ["Sam Altman"] and page["autopilot"]["posts_today"] == 1
    page = (await q("PUT", "/rules", json={"max_per_day": 0})).json()
    assert len(rows(page)) == 3                                                           # no limit again
    assert (await q("PUT", "/rules", json={"max_per_day": -1})).status_code == 422
    assert (await q("PUT", "/rules", json={"max_per_day": 201})).status_code == 422


async def test_the_daily_limit_resets_at_midnight_in_the_day_zone(q):
    from app.modules.distribution.queue import day_of
    q.clock.now = T0.replace(hour=3, minute=5)                                            # 3:05 UTC = 10:05 PM New York, the day before
    await q("PUT", "/rules", json={"max_per_day": 1, "per_hour": 1, "gap_minutes": 60})
    r = rows(await built(q))
    assert [x["slot_at"][11:16] for x in r] == ["04:00", "05:00"]                         # 11 PM ET (day 1) and 12 AM ET (day 2)
    assert day_of(q.clock.now) != day_of(q.clock.now.replace(hour=5))


# ------------------------------------------------------------------ reliability: statuses always end, scheduler health

async def test_an_unexpected_error_fails_the_send_instead_of_leaving_it_sending(q, monkeypatch):
    await built(q)
    await q("POST", "/pause", json={"paused": False})

    async def broken(*a, **k):
        raise KeyError("id")
    monkeypatch.setattr(providers.PROVIDERS["facebook"], "publish", broken)
    q.clock.now = T0 + timedelta(minutes=21)
    assert await queue.publish_due(q.db, q.clock.now) == {"published": 1, "failed": 1, "held": 0, "missed": 0}   # x still went out
    send = await q.db[DIST_SENDS].find_one({"account_id": "fb_lk"})
    assert send["status"] == "failed" and "Unexpected error while posting (KeyError)" in send["error"] and send["finished_at"]


async def test_a_send_left_sending_by_a_restart_is_closed_not_reposted(q):
    await built(q)
    await q("POST", "/pause", json={"paused": False})
    send = await q.db[DIST_SENDS].find_one({"account_id": "fb_lk"})
    await q.db[DIST_SENDS].update_one({"_id": send["_id"]}, {"$set": {"status": "sending", "started_at": T0}})
    q.clock.now = T0 + timedelta(minutes=5)                                              # still within 10 minutes: left alone
    await queue.publish_due(q.db, q.clock.now)
    assert (await q.db[DIST_SENDS].find_one({"_id": send["_id"]}))["status"] == "sending"
    q.clock.now = T0 + timedelta(minutes=11)
    await queue.publish_due(q.db, q.clock.now)
    after = await q.db[DIST_SENDS].find_one({"_id": send["_id"]})
    assert after["status"] == "failed" and "Check the page on the platform" in after["error"]
    assert "facebook" not in [p[0] for p in q.fake.posts]                                # facebook was not posted again


async def test_the_page_says_when_the_scheduler_is_not_running(q):
    assert (await q("GET")).json()["autopilot"]["scheduler_running"] is False            # never ticked
    await queue.run_autopilot(q.db)
    assert (await q("GET")).json()["autopilot"]["scheduler_running"] is True
    q.clock.now = T0 + timedelta(minutes=4)
    assert (await q("GET")).json()["autopilot"]["scheduler_running"] is False            # silent for over 3 minutes


def test_section_pages_are_not_posted_as_stories():
    for title in ("Latest News", "NEWS", "Top stories", "Today's Headlines", "Home | Example Times", "  ", None):
        assert not queue.usable_title(title), title
    for title in ("Central Sydney traffic fines rise", "Breaking news: quake hits the coast", "Latest news on the flood warning",
                  "Wind alerts in effect", "Quick Hits"):
        assert queue.usable_title(title), title



# ------------------------------------------------------------------ Facebook must be able to read the page before a link post

async def test_an_unreadable_page_is_tried_again_not_posted_bare(q, monkeypatch):
    await built(q)
    await q("POST", "/pause", json={"paused": False})
    answers = [False, True]

    async def readable(self, token, url):
        return answers.pop(0)
    monkeypatch.setattr(providers.Facebook, "readable", readable)
    q.clock.now = T0 + timedelta(minutes=16)                                             # 14:21: facebook due
    await queue.publish_due(q.db, q.clock.now)
    send = await q.db[DIST_SENDS].find_one({"account_id": "fb_lk"})
    assert send["status"] == "queued" and send["read_tries"] == 1 and "Trying again in 5 minutes" in send["error"]
    assert not [p for p in q.fake.posts if p[0] == "facebook"]                           # nothing posted with a bare card
    q.clock.now = T0 + timedelta(minutes=22)                                             # 5 minutes later: readable now
    await queue.publish_due(q.db, q.clock.now)
    assert (await q.db[DIST_SENDS].find_one({"_id": send["_id"]}))["status"] == "published"
    assert len([p for p in q.fake.posts if p[0] == "facebook"]) == 1


async def test_a_page_that_stays_unreadable_fails_after_three_tries(q, monkeypatch):
    await built(q)
    await q("POST", "/pause", json={"paused": False})

    async def never(self, token, url):
        return False
    monkeypatch.setattr(providers.Facebook, "readable", never)
    for minutes in (16, 22, 28):
        q.clock.now = T0 + timedelta(minutes=minutes)
        await queue.publish_due(q.db, q.clock.now)
    send = await q.db[DIST_SENDS].find_one({"account_id": "fb_lk"})
    assert send["status"] == "failed" and "Tried 3 times" in send["error"] and not [p for p in q.fake.posts if p[0] == "facebook"]


async def test_readable_needs_a_title_and_picture_and_tolerates_scrape_errors(monkeypatch):
    import httpx as _httpx
    fb = providers.PROVIDERS["facebook"]
    for answer, expected in (({"title": "Iran war updates", "url": "https://s.test/n", "image": [{"url": "https://s.test/og.png"}]}, True),
                             ({"title": "https://s.test/n", "url": "https://s.test/n"}, False),                    # what a failed read returns
                             ({"title": "Iran war updates", "url": "https://s.test/n"}, False)):
        monkeypatch.setattr(providers, "_transport", _httpx.MockTransport(lambda req, a=answer: _httpx.Response(200, json=a)))
        assert await fb.readable("tok", "https://s.test/n") is expected
    monkeypatch.setattr(providers, "_transport", _httpx.MockTransport(lambda req: _httpx.Response(500, json={"error": {"message": "boom"}})))
    assert await fb.readable("tok", "https://s.test/n") is True                          # Graph trouble: post as before
