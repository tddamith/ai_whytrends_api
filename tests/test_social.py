import json

import httpx
import pytest

from app.modules.collector import http as chttp

PUBLIC = "/api/public/v1/social/trending"


def post(i, **kw):
    d = {"id": f"p{i}", "title": f"Post {i}", "subreddit": "news", "permalink": f"/r/news/comments/p{i}/x/", "domain": "bbc.com",
         "score": i * 10, "num_comments": i, "thumbnail": "https://img.test/t.jpg", "link_flair_text": None, "created_utc": 1_760_000_000,
         "secret_field": "leak", **kw}
    return {"kind": "t3", "data": d}


def reddit(children):
    return json.dumps({"data": {"children": children}}).encode()


@pytest.mark.asyncio
async def test_trending_filters_sorts_whitelists_and_caches(tclient):
    calls = []

    def handler(req: httpx.Request):
        calls.append(req)
        return httpx.Response(200, content=reddit([post(1), post(3), post(2, over_18=True), post(4, stickied=True), post(5, thumbnail="self")]))

    chttp._transport = httpx.MockTransport(handler)
    r = await tclient.get(PUBLIC + "?limit=2")
    assert r.status_code == 200
    items = r.json()["items"]
    assert [i["id"] for i in items] == ["p5", "p3"]          # sorted by score, nsfw + stickied dropped, limit applied
    assert items[0]["thumbnail"] is None and "secret_field" not in items[0]
    assert items[1]["url"] == "https://www.reddit.com/r/news/comments/p3/x/"
    assert calls[0].headers["user-agent"].startswith("web:")
    await tclient.get(PUBLIC)
    assert len(calls) == 1                                    # second call served from Redis


@pytest.mark.asyncio
async def test_trending_503_when_reddit_blocks(tclient):
    chttp._transport = httpx.MockTransport(lambda req: httpx.Response(403))
    r = await tclient.get(PUBLIC)
    assert r.status_code == 503 and r.headers["retry-after"] == "60"
