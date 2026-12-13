"""Claude social posts: parsing, headline truncation, the job, and posting once. Claude, the card renderer and Facebook are fakes."""
import json
from types import SimpleNamespace

import httpx
import pytest

from app.core.config import get_settings
from app.core.database import AI_USAGE, DIST_SENDS, HEADLINES, SEO_ARTICLES, SOCIAL_POSTS, utcnow
from app.modules.distribution import providers
from app.modules.social_posts import card, claude, service
from app.modules.social_posts.parsing import InvalidPost, extract_json, hashtags, parse_post, truncate
from app.modules.social_posts.prompt import MAX_BODY, user_message
from tests.test_distribution_articles import account, published

AID, HID = "a" * 24, "b" * 24
GOOD = {"caption": "Why is the basin on alert?\nWater is rising.\nhttps://x.test/nope", "hashtags": ["#FloodWarning", "kala oya", "Weather", "weather"],
        "card_headline": "Flood warning issued for low-lying areas of the Kala Oya basin as rain continues", "card_kicker": "weather update now", "image_prompt": "A river in heavy rain"}


def test_parses_fenced_and_chatty_answers():
    for text in (json.dumps(GOOD), "```json\n" + json.dumps(GOOD) + "\n```", "Here you go {not json} " + json.dumps(GOOD) + " thanks"):
        assert extract_json(text)["image_prompt"] == "A river in heavy rain"
    with pytest.raises(InvalidPost):
        extract_json("sorry, no")


def test_validates_and_cleans_the_fields():
    p = parse_post(json.dumps(GOOD))
    assert p["caption"] == "Why is the basin on alert?\nWater is rising."            # links never go in the caption
    assert p["hashtags"] == ["#FloodWarning", "#KalaOya", "#Weather"] and p["card_kicker"] == "WEATHER UPDATE"
    assert len(p["card_headline"]) <= 70 and p["card_headline"].endswith("…")
    for broken in ({**GOOD, "caption": ""}, {**GOOD, "hashtags": ["one"]}, {**GOOD, "card_headline": None}, {k: v for k, v in GOOD.items() if k != "image_prompt"}):
        with pytest.raises(InvalidPost):
            parse_post(json.dumps(broken))
    assert hashtags("nope") == []


def test_truncates_headlines_at_a_word_boundary():
    assert truncate("Short one") == "Short one"
    assert truncate("x" * 70) == "x" * 70
    assert truncate("The quick brown fox jumps over", 16) == "The quick brown…"
    assert truncate("The quick brown fox jumps over", 14) == "The quick…"
    assert truncate("Heavy rain, floods", 13) == "Heavy rain…"                       # no dangling comma
    assert truncate("A" + "b" * 100, 20) == "A" + "b" * 18 + "…"


def test_the_article_text_is_capped():
    message = user_message({"title": "T", "excerpt": "y" * 5000, "url": "https://s.test/news/t"}, "be brief")
    assert message.count("y") <= MAX_BODY + 5 and "be brief" in message


class Fake:
    """Stands in for AsyncAnthropic: returns the queued answers."""

    def __init__(self, *answers):
        self.answers, self.requests = list(answers), []
        self.messages = self
        self.beta = SimpleNamespace(messages=self)

    async def create(self, **kw):
        self.requests.append(kw)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return SimpleNamespace(model=kw["model"], stop_reason="end_turn", usage=SimpleNamespace(input_tokens=100, output_tokens=40), _request_id="req_1",
                               content=[SimpleNamespace(type="text", text=answer)])


@pytest.fixture
async def env(tdb, monkeypatch):
    s = get_settings()
    for name, value in {"anthropic_api_key": "test-key", "distribution_site_url": "https://site.test", "og_render_secret": "s3cret",
                        "distribution_token_key": "k" * 40}.items():
        monkeypatch.setattr(s, name, value)
    calls = []

    def handler(req: httpx.Request):
        calls.append(req.url.host + req.url.path)
        if req.url.path == "/api/og-card":
            assert req.headers["x-og-secret"] == "s3cret"
            return httpx.Response(200, json={"url": "https://site.test/uploads/og/kala-1.jpg", "path": "/x/kala-1.jpg"})
        return httpx.Response(200, json={"id": "page_77"})
    monkeypatch.setattr(card, "_transport", httpx.MockTransport(handler))
    monkeypatch.setattr(providers, "_transport", httpx.MockTransport(handler))
    await published(tdb, AID, "kala-oya-flood", "Minor flood warning for the Kala Oya basin", "LK", "Weather", 1)
    await account(tdb, "fb", "facebook", "Buzzwhy", "WW")
    return SimpleNamespace(db=tdb, calls=calls, patch=monkeypatch)


def use(env, *answers) -> Fake:
    fake = Fake(*answers)
    env.patch.setattr(claude, "_client", fake)
    return fake


async def test_publish_job_writes_the_post_and_card_and_logs_tokens(env):
    fake = use(env, json.dumps(GOOD))
    await service.on_publish(env.db, AID)
    assert await service.run_jobs(env.db) == 1
    d = await service.get(env.db, AID)
    assert d["ai_status"] == "ready" and d["og_card_url"].endswith("kala-1.jpg") and d["social_hashtags"][0] == "#FloodWarning"
    assert d["ai_input_tokens"] == 100 and await env.db[AI_USAGE].count_documents({}) == 1
    assert fake.requests[0]["max_tokens"] == 1024 and fake.requests[0]["thinking"] == {"type": "between_tools"}
    assert not any(c.endswith("/feed") for c in env.calls)                           # AUTO_POST_FACEBOOK is off
    await service.on_publish(env.db, AID)                                             # an update is not a new post
    assert await service.run_jobs(env.db) == 0


async def test_an_unreadable_answer_is_retried_once_then_fails_with_the_reason(env):
    fake = use(env, "nope", "still nope")
    await service.enqueue(env.db, AID, "manual")
    await service.run_jobs(env.db)
    d = await service.get(env.db, AID)
    assert d["ai_status"] == "failed" and "not usable after a retry" in d["ai_error"]
    assert len(fake.requests) == 2 and "Return only valid JSON" in fake.requests[1]["messages"][0]["content"]
    assert await env.db[AI_USAGE].count_documents({}) == 2


async def test_auto_post_posts_once_and_the_queue_will_not_repeat_it(env):
    env.patch.setattr(get_settings(), "auto_post_facebook", True)
    use(env, json.dumps(GOOD))
    await service.on_publish(env.db, AID)
    await service.run_jobs(env.db)
    d = await service.get(env.db, AID)
    assert d["ai_status"] == "posted" and d["fb_post_id"] == "page_77"
    with pytest.raises(service.SocialError, match="already on your Facebook Page"):
        await service.post_to_facebook(env.db, AID)
    assert sum(c.endswith("/feed") for c in env.calls) == 1
    assert await env.db[DIST_SENDS].count_documents({"article_id": AID, "platform": "facebook", "status": "published"}) == 1


async def test_does_not_post_what_the_queue_already_posted(env):
    use(env, json.dumps(GOOD))
    await service.enqueue(env.db, AID, "manual")
    await service.run_jobs(env.db)
    await env.db[DIST_SENDS].insert_one({"_id": "s1", "article_id": AID, "platform": "facebook", "status": "published"})
    with pytest.raises(service.SocialError, match="queue has already posted"):
        await service.post_to_facebook(env.db, AID)


async def test_headlines_work_on_demand_and_regeneration_is_limited(env):
    await env.db[HEADLINES].insert_one({"_id": HID, "title": "Seth Rogen on comedy", "url": "https://n.test/1", "keyword": "seth rogen", "last_seen": utcnow()})
    use(env, *[json.dumps(GOOD)] * 12)
    for _ in range(service.MANUAL_PER_HOUR):
        await service.request_generate(env.db, HID)
        await service.run_jobs(env.db)
    with pytest.raises(service.SocialError) as e:
        await service.request_generate(env.db, HID)
    assert e.value.status == 429 and (await service.get(env.db, HID))["url"].startswith("https://site.test/news/seth-rogen-on-comedy-")


async def test_edit_keeps_hashtags_clean(env):
    use(env, json.dumps(GOOD))
    await service.enqueue(env.db, AID, "manual")
    await service.run_jobs(env.db)
    await service.edit(env.db, AID, "My words https://x.test", ["#a b", "Two"])
    d = await env.db[SOCIAL_POSTS].find_one({"_id": AID})
    assert d["social_caption"] == "My words" and d["social_hashtags"] == ["#AB", "#Two"]


async def test_admin_routes_need_the_key_and_session_and_the_card_is_public(tclient, env):
    assert (await tclient.get(f"/api/v1/distribution/social-posts/{AID}")).status_code == 401
    r = await tclient.get(f"/api/public/v1/social-cards/{AID}")
    assert r.status_code == 200 and r.json() == {"url": None, "alt": None}
    use(env, json.dumps(GOOD))
    await service.enqueue(env.db, AID, "manual")
    await service.run_one(env.db, AID)
    assert (await tclient.get(f"/api/public/v1/social-cards/{AID}")).json()["url"].endswith("kala-1.jpg")
    assert (await service.usage_by_day(env.db))[0]["output_tokens"] == 40


async def test_publishing_queues_the_job_without_writing_the_post(env):
    from app.core.database import RESEARCH_REPORTS
    from app.modules.seo import publishing
    env.patch.setattr(publishing, "check_publishable", lambda art: None)
    await env.db[RESEARCH_REPORTS].insert_one({"_id": "r1", "status": "completed"})
    art = {"_id": "c" * 24, "research_id": "r1", "revision": 1, "geo": "US", "language": "en", "publication": {"state": "draft"},
           "content": {"slug": "new-story", "headline": "New story", "excerpt": "Something happened.", "category": "World"}}
    await env.db[SEO_ARTICLES].insert_one({**art, "slug": "new-story"})
    fake = use(env, json.dumps(GOOD))
    await publishing.publish(env.db, art, None, False)
    d = await service.get(env.db, "c" * 24)
    assert d and d["ai_status"] == "pending" and not fake.requests


# ------------------------------------------------------------------ the 1080x1080 post image (BuzzWhy post template)

def photo_renderer(env, refuse_photo=False):
    def handler(req: httpx.Request):
        env.calls.append(req.url.host + req.url.path)
        if req.url.path == "/api/og-card":
            body = json.loads(req.content)
            env.calls.append(("payload", body.get("summary"), body.get("highlight")))
            return httpx.Response(200, json={"url": "https://site.test/uploads/og/kala-2.jpg", "path": "/x/kala-2.jpg",
                                              "post_url": "https://site.test/uploads/og/kala-2-post.jpg", "post_path": "/x/kala-2-post.jpg"})
        if req.url.path.endswith("/photos"):
            if refuse_photo:
                return httpx.Response(400, json={"error": {"message": "Invalid image", "code": 324}})
            return httpx.Response(200, json={"id": "photo_1", "post_id": "page_photo_1"})
        return httpx.Response(200, json={"id": "page_77"})
    env.patch.setattr(card, "_transport", httpx.MockTransport(handler))
    env.patch.setattr(providers, "_transport", httpx.MockTransport(handler))


async def test_the_post_image_goes_out_as_a_photo_with_the_link_in_the_caption(env):
    photo_renderer(env)
    use(env, json.dumps(GOOD))
    await service.enqueue(env.db, AID, "manual")
    await service.run_jobs(env.db)
    d = await service.get(env.db, AID)
    assert d["post_card_url"].endswith("kala-2-post.jpg") and service.view(d)["post_card_url"] == d["post_card_url"]
    await service.post_to_facebook(env.db, AID)
    assert any(isinstance(c, str) and c.endswith("/photos") for c in env.calls) and not any(isinstance(c, str) and c.endswith("/feed") for c in env.calls)
    assert (await service.get(env.db, AID))["fb_post_id"] == "page_photo_1"


async def test_a_refused_picture_falls_back_to_a_link_post(env):
    photo_renderer(env, refuse_photo=True)
    use(env, json.dumps(GOOD))
    await service.enqueue(env.db, AID, "manual")
    await service.run_jobs(env.db)
    await service.post_to_facebook(env.db, AID)
    sent = [c.rsplit("/", 1)[-1] for c in env.calls if isinstance(c, str) and c.endswith(("/photos", "/feed"))]
    assert sent == ["photos", "feed"] and (await service.get(env.db, AID))["fb_post_id"] == "page_77"


async def test_older_posts_get_their_post_image_drawn_once_without_claude(env):
    fake = use(env, json.dumps(GOOD))
    await service.enqueue(env.db, AID, "manual")
    await service.run_jobs(env.db)                                     # old renderer: no post image
    assert (await service.get(env.db, AID)).get("post_card_url") is None
    await env.db[SOCIAL_POSTS].update_one({"_id": AID}, {"$unset": {"post_card_url": ""}})   # as saved before this change
    photo_renderer(env)
    await service.run_jobs(env.db)                                     # the scheduler step draws it from the saved text
    d = await service.get(env.db, AID)
    assert d["post_card_url"].endswith("kala-2-post.jpg") and len(fake.requests) == 1
