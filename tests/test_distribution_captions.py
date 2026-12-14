"""Share captions: the trending keyword opens the post, a call to action leads to the story, hashtags close it; each platform's limit holds."""
from app.modules.distribution.providers import PROVIDERS, Post, caption, hashtag

URL = "https://site.test/news/malaga-barcelona-abc?utm_source=x&utm_medium=social&utm_campaign=autopilot"
POST = Post("Málaga - Barcelona hoy, en directo: última hora del partido", URL, "https://img.test/p.jpg", "málaga vs barcelona")


HEADLINE = "Málaga - Barcelona hoy, en directo: última hora del partido"


def test_hashtags():
    assert hashtag("málaga vs barcelona") == "#MalagaVsBarcelona"
    assert hashtag("penguins vs. lightning!") == "#PenguinsVsLightning"
    assert hashtag("පොලිසිය") is None and hashtag("2026") is None            # nothing usable left
    assert hashtag("australia national cricket team vs new zealand national cricket team") is None   # too long


def test_facebook_and_linkedin_post_the_hashtag_and_title_over_a_link_card():
    for platform in ("facebook", "linkedin"):
        assert PROVIDERS[platform].text(POST) == f"#MalagaVsBarcelona\n\n{HEADLINE}"


def test_x_and_instagram_get_the_link_as_the_last_line():
    for platform in ("x", "instagram"):
        assert PROVIDERS[platform].text(POST) == f"#MalagaVsBarcelona\n\n{HEADLINE}\n\n{URL}"
    long = PROVIDERS["x"].text(Post("Breaking " * 60, URL, None, "málaga vs barcelona"))
    assert len(long) - len(URL) + 23 <= 280 and "…" in long and long.endswith(URL) and long.startswith("#MalagaVsBarcelona")


def test_titles_stay_plain_on_reddit_and_pinterest():
    assert PROVIDERS["reddit"].text(POST) == HEADLINE
    assert PROVIDERS["pinterest"].text(POST) == HEADLINE


def test_a_tight_limit_drops_the_hashtag_before_cutting_the_title_short():
    assert caption(POST, 50, url_in_text=False) == HEADLINE[:49].rstrip() + "…"


def test_no_keyword_or_no_usable_hashtag_leaves_the_title():
    assert PROVIDERS["linkedin"].text(Post("Minor flood warning", URL)) == "Minor flood warning"


# ------------------------------------------------------------------ Facebook: the queue shares a link, Post creation posts a photo

import httpx  # noqa: E402
import pytest  # noqa: E402

from app.modules.distribution import providers  # noqa: E402
from app.modules.distribution.providers import PlatformError  # noqa: E402

PAGE = {"external_id": "page1"}
FB_URL = "https://getbuzzwhy.com/news/brian-kelly-abc?utm_source=facebook"


def fake_graph(monkeypatch, refuse=()):
    calls = []

    def handler(req: httpx.Request):
        form = dict(httpx.QueryParams(req.content.decode()))
        if form.get("scrape"):                    # the read-the-page check before a link post: the page is fine
            return httpx.Response(200, json={"id": form["id"], "url": form["id"], "title": "Brian Kelly", "image": [{"url": "https://getbuzzwhy.com/og.png"}]})
        calls.append((req.url.path.rsplit("/", 1)[-1], form.get("url")))
        if req.url.path.endswith("/photos"):
            if form["url"] in refuse:
                return httpx.Response(400, json={"error": {"message": "Invalid image", "code": 324}})
            return httpx.Response(200, json={"id": "photo1", "post_id": "page1_post1"})
        return httpx.Response(200, json={"id": "page1_feed1"})

    monkeypatch.setattr(providers, "_transport", httpx.MockTransport(handler))
    return calls


CARD = "https://getbuzzwhy.com/post-image/abc?v=1&size=square"


async def test_the_queue_shares_the_article_as_a_link_card(monkeypatch):
    post = Post("Brian Kelly emerges as a candidate", FB_URL, "https://img.test/k.jpg", "brian kelly")
    calls = fake_graph(monkeypatch)
    res = await PROVIDERS["facebook"].publish("tok", PAGE, post)
    assert calls == [("feed", None)] and res.post_id == "page1_feed1"
    assert PROVIDERS["facebook"].text(post) == "#BrianKelly\n\nBrian Kelly emerges as a candidate"      # the card is the link


def test_a_keyword_that_cant_be_a_hashtag_still_opens_the_post():
    assert PROVIDERS["facebook"].text(Post("Police news", FB_URL, None, "පොලිසිය")) == "🔎 පොලිසිය\n\nPolice news"


async def test_post_creation_posts_its_card_as_a_photo_and_falls_back_to_a_link(monkeypatch):
    post = Post("Brian Kelly", FB_URL, CARD, "brian kelly")
    calls = fake_graph(monkeypatch)
    await PROVIDERS["facebook"].publish("tok", PAGE, post)
    assert calls == [("photos", CARD)] and FB_URL in PROVIDERS["facebook"].text(post)
    calls = fake_graph(monkeypatch, refuse={CARD})
    await PROVIDERS["facebook"].publish("tok", PAGE, post)
    assert calls == [("photos", CARD), ("feed", None)]


async def test_a_photo_post_is_never_retried_after_a_network_error(monkeypatch):
    def down(req):
        raise httpx.ConnectTimeout("slow")
    monkeypatch.setattr(providers, "_transport", httpx.MockTransport(down))
    with pytest.raises(PlatformError, match="could not reach"):                             # it may have posted: don't post twice
        await PROVIDERS["facebook"].publish("tok", PAGE, Post("Brian Kelly", FB_URL, CARD, "brian kelly"))


def test_custom_captions_get_the_keyword_hashtag_on_their_first_line_once():
    own = Post("Brian Kelly", FB_URL, None, "brian kelly", "Brian Kelly could be heading to Western Michigan.\nHere is what we know.")
    text = PROVIDERS["facebook"].text(own)
    assert text.split("\n")[0] == "Brian Kelly could be heading to Western Michigan. #BrianKelly" and FB_URL not in text   # the card carries the link
    already = Post("Brian Kelly", FB_URL, None, "brian kelly", "Why #BrianKelly is trending")
    assert PROVIDERS["facebook"].text(already).count("#BrianKelly") == 1
    assert PROVIDERS["reddit"].text(own) == own.custom[:300] or "#" not in PROVIDERS["reddit"].text(own)
