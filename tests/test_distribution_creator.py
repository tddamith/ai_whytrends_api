"""Post creation: Gemini is faked (no network). Uses the queue tests' fixture: fixed clock and faked platforms."""
import json

import httpx
import pytest

from app.core.config import get_settings
from app.core.database import DIST_CREATIONS, DIST_QUEUE, DIST_SENDS
from app.modules.distribution import creator, queue
from tests.test_distribution_queue import KEY, built, q, rows  # noqa: F401 - `q` is the fixture

URL = "/api/v1/distribution/creator"


@pytest.fixture
def gemini(monkeypatch):
    asked = []

    def handler(req):
        asked.append(json.loads(req.content)["contents"][0]["parts"][0]["text"])
        answer = {"tag": "Weather", "headline": "Kala Oya flood warning", "highlight": "Kala Oya", "summary": "Low-lying areas should stay alert.", "facts": [{"big": "20,000", "small": "cusecs released"}],
                  "captions": {"facebook": "A minor flood warning is in place for the Kala Oya basin.", "x": "Kala Oya flood warning.",
                               "instagram": "20,000 cusecs released.", "linkedin": "Read https://evil.test now", "pinterest": "Flood warning", "reddit": "Flood warning"}}
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": json.dumps(answer)}]}}]})

    monkeypatch.setattr(get_settings(), "gemini_api_key", "test-key")
    monkeypatch.setattr(creator, "_transport", httpx.MockTransport(handler))
    return asked


async def call(q, method, path="", **kw):
    page = await q("GET")                      # the fixture owns the session
    headers = {"X-API-Key": KEY, "X-Admin-Session": page.request.headers["x-admin-session"]}
    return await q.client.request(method, URL + path, headers=headers, **kw)


async def flood(q):
    await built(q)
    return next(r for r in rows((await call(q, "GET")).json()) if r["keyword"] == "Kala Oya flood")


async def test_without_a_key_the_default_caption_is_shown_and_generating_explains(q):
    row = await flood(q)
    page = (await call(q, "GET")).json()
    assert page["gemini"]["configured"] is False and row["creation"] is None
    assert "Minor flood warning" in row["posts"][0]["text"]
    r = await call(q, "POST", f"/items/{row['id']}/generate", json={})
    assert r.status_code == 409 and "GEMINI_API_KEY" in r.json()["detail"]


async def test_generate_drops_numbers_and_links_the_story_does_not_have(q, gemini):
    row = await flood(q)
    r = await call(q, "POST", f"/items/{row['id']}/generate", json={"tone": "punchy"})
    assert r.status_code == 200, r.text
    made = next(x for x in rows(r.json()) if x["id"] == row["id"])["creation"]
    assert made["tone"] == "punchy" and made["headline"] == "Kala Oya flood warning"
    assert made["facts"] == [] and "instagram" not in made["captions"]          # 20,000 is not in the story
    assert made["captions"]["linkedin"] == "Read  now"                          # links are removed
    assert "short and punchy" in gemini[0] and "Minor flood warning" in gemini[0]


async def test_post_card_carries_the_highlight_summary_and_date(q, gemini):
    row = await flood(q)
    assert (await call(q, "POST", f"/items/{row['id']}/generate", json={})).status_code == 200
    card = (await q.client.get(f"/api/public/v1/post-cards/{row['article']['id']}")).json()
    assert card["highlight"] == "Kala Oya" and card["summary"] == "Low-lying areas should stay alert." and card["date"]


async def test_edited_caption_and_card_are_what_gets_published_and_survive_a_rebuild(q, gemini):
    row = await flood(q)
    r = await call(q, "PATCH", f"/items/{row['id']}", json={"captions": {"x": "My own words"}, "style": "brand", "headline": "Flood alert"})
    assert r.status_code == 200, r.text
    await built(q)
    row = await flood(q)
    x = next(p for p in row["posts"] if p["platform"] == "x")
    assert x["text"].startswith("My own words #KalaOyaFlood\n\nhttps://site.test/news/kala-oya-flood?utm_source=x")   # the keyword hashtag is added
    card = (await q.client.get(f"/api/public/v1/post-cards/{row['article']['id']}")).json()
    assert card["headline"] == "Flood alert" and card["style"] == "brand"

    item = await q.db[DIST_QUEUE].find_one({"_id": row["id"]})
    creation = await q.db[DIST_CREATIONS].find_one({"_id": item["article"]["id"]})
    post = creator.post_for(item, creation, "instagram", "https://site.test/n")
    assert post.image_url.startswith("https://site.test/post-image/a-flood?v=") and post.image_url.endswith("size=square&t=classic&d=2")
    res = await call(q, "POST", f"/items/{row['id']}/publish", json={"key": "creator-click-1"})   # Post creation's "Post now"
    assert res.status_code == 200, res.text
    assert any(p == "x" and "My own words" in body for p, body in q.fake.posts)
    assert (await call(q, "PATCH", f"/items/{row['id']}", json={"captions": {"x": "late"}})).status_code == 409


async def test_the_queue_posts_its_own_text_whatever_post_creation_saved(q):
    row = await flood(q)
    await call(q, "PATCH", f"/items/{row['id']}", json={"captions": {"x": "My own words"}})
    item = await q.db[DIST_QUEUE].find_one({"_id": row["id"]})
    await queue.set_paused(q.db, False)
    q.clock.now = item["slot_at"].replace(tzinfo=q.clock.now.tzinfo) + queue.SEND_STAGGER * 3
    await queue.publish_due(q.db, q.clock.now)
    sent = [body for p, body in q.fake.posts if p == "x"]
    assert sent and "#KalaOyaFlood" in sent[0] and "My own words" not in sent[0]


async def test_later_moves_the_post_and_a_rebuild_keeps_it(q):
    row = await flood(q)
    before = (await q.db[DIST_QUEUE].find_one({"_id": row["id"]}))["slot_at"]
    assert (await call(q, "POST", f"/items/{row['id']}/later")).status_code == 200
    await built(q)
    item = await q.db[DIST_QUEUE].find_one({"_id": row["id"]})
    assert item and (item["slot_at"] - before).total_seconds() == 3600
    assert await q.db[DIST_QUEUE].count_documents({"keyword_id": "flood"}) == 1
    assert (await call(q, "POST", f"/items/{row['id']}/skip")).status_code == 200
    assert await q.db[DIST_QUEUE].find_one({"_id": row["id"]}) is None and await q.db[DIST_SENDS].count_documents({"item_id": row["id"]}) == 0


# ------------------------------------------------------------------ publishing settings

def settings(**over):
    return {"platforms": ["x"], "format": "image", "style": "brand", "template": "split", "tone": "punchy", "auto": False, **over}


async def test_settings_default_to_manual_and_are_saved(q):
    assert (await call(q, "GET")).json()["settings"]["auto"] is False
    r = await call(q, "PUT", "/settings", json=settings())
    assert r.status_code == 200 and r.json()["settings"] == settings()
    assert (await call(q, "PUT", "/settings", json=settings(auto=True))).status_code == 409        # no Gemini key
    assert (await call(q, "PUT", "/settings", json=settings(platforms=[]))).status_code == 422
    assert (await call(q, "PUT", "/settings", json=settings(platforms=["myspace"]))).status_code == 422


async def test_new_posts_take_the_default_style_and_tone(q, gemini):
    await call(q, "PUT", "/settings", json=settings())
    row = await flood(q)
    await call(q, "POST", f"/items/{row['id']}/generate", json={})
    made = next(x for x in rows((await call(q, "GET")).json()) if x["id"] == row["id"])["creation"]
    assert made["style"] == "brand" and made["tone"] == "punchy"


async def test_post_now_leaves_unchosen_platforms_with_the_queue(q):
    await call(q, "PUT", "/settings", json=settings(platforms=["x"]))
    row = await flood(q)
    assert [p["platform"] for p in row["posts"]] == ["x"]
    r = await call(q, "POST", f"/items/{row['id']}/publish", json={"key": "creator-click-2"})
    assert r.status_code == 200, r.text
    sends = {s["platform"]: s["status"] for s in await q.db[DIST_SENDS].find({"item_id": row["id"]}).to_list(length=20)}
    assert sends.pop("x") == "published" and sends and set(sends.values()) == {"queued"}
    await call(q, "PUT", "/settings", json=settings(platforms=["reddit"]))
    other = next(x for x in rows((await call(q, "GET")).json()) if x["id"] != row["id"])
    assert (await call(q, "POST", f"/items/{other['id']}/publish", json={"key": "creator-click-3"})).status_code == 409


async def send_slot(q, row):
    item = await q.db[DIST_QUEUE].find_one({"_id": row["id"]})
    await queue.set_paused(q.db, False)
    q.clock.now = item["slot_at"].replace(tzinfo=q.clock.now.tzinfo) + queue.SEND_STAGGER * 3
    await queue.publish_due(q.db, q.clock.now)
    return [body for p, body in q.fake.posts if p == "x"]


async def test_automatic_publishing_writes_and_posts_without_a_click(q, gemini):
    await call(q, "PUT", "/settings", json=settings(auto=True))
    row = await flood(q)
    assert await creator.create_missing(q.db, limit=20, now=q.clock.now) > 0
    assert await creator.create_missing(q.db, limit=20, now=q.clock.now) == 0
    assert any("Kala Oya flood warning." in body for body in await send_slot(q, row))


async def test_automatic_publishing_falls_back_to_the_queue_post_when_nothing_was_written(q, gemini):
    await call(q, "PUT", "/settings", json=settings(auto=True))
    row = await flood(q)
    sent = await send_slot(q, row)
    assert sent and "#KalaOyaFlood" in sent[0]


def test_the_template_is_part_of_the_post_image_url(monkeypatch):
    from datetime import datetime, timezone
    from app.modules.distribution import creator
    monkeypatch.setattr(get_settings(), "distribution_site_url", "https://getbuzzwhy.com")
    made = {"updated_at": datetime(2026, 12, 13, tzinfo=timezone.utc)}
    d = f"&d={creator.CARD_DESIGN}"                                         # the design version: a redraw is a new URL, never a cached old picture
    assert creator.card_url("a1", made, "facebook").endswith("&size=square&t=classic" + d)
    assert creator.card_url("a1", made, "facebook", "split").endswith("&size=square&t=split" + d)
    assert creator.card_url("a1", made, "pinterest", "headline").endswith("&size=portrait&t=headline" + d)
    assert creator.card_url("a1", made, "facebook", "nonsense").endswith("&t=classic" + d)
