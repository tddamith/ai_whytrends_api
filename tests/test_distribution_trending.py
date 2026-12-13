"""Publishing queue · "trending" source: each country's current Google Trends list (the website's "10 trending searches"), top N, in order."""
from datetime import timedelta

from app.core.database import DIST_SENDS, DIST_SETTINGS, TOPICS
from app.modules.collector.ingest import headline_id
from app.modules.distribution.queue import headline_slug
from tests.test_distribution_queue import T0, built, q, rows  # noqa: F401


def topic(_id, keyword, country, traffic, *, seen=T0 - timedelta(minutes=5), news=True, image=None):
    items = [{"title": f"{keyword.title()} story", "url": f"https://pub.test/{_id}", "source": "Pub", "image": image},
             {"title": f"{keyword.title()} second story", "url": f"https://pub.test/{_id}-2", "source": "Pub"}] if news else []
    return {"_id": _id, "keyword": keyword, "country": country, "approx_traffic": traffic, "approx_traffic_label": f"{traffic:,}+",
            "published_at": seen - timedelta(minutes=30), "first_seen": seen - timedelta(hours=1), "last_seen": seen,
            "news": items, "news_count": len(items), "growth_pct": 300.0}


async def use_trending(q, **extra):  # noqa: F811
    await q.db[DIST_SETTINGS].update_one({"_id": "queue"}, {"$set": {"source": "trending", **extra}}, upsert=True)
    await q.db[TOPICS].insert_many(
        [topic(f"us{i}", f"us search {i}", "US", t) for i, t in enumerate([2000, 50000, 500, 10000, 200, 100000], 1)]
        + [topic("us-old", "yesterday's search", "US", 999999, seen=T0 - timedelta(hours=1)),       # not in the current list
           topic("us-none", "no news search", "US", 20000, news=False),
           topic("gb1", "uk search", "GB", 5000)])


async def test_queue_follows_each_countrys_current_top_searches_in_order(q):  # noqa: F811
    await use_trending(q)
    page = await built(q)
    r = rows(page)
    # US and GB lists interleave by rank: US #1 (100K), GB #1, US #2 (50K), ...; the old search and the newsless one never appear
    assert [x["keyword"] for x in r][:4] == ["us search 6", "uk search", "us search 2", "us search 4"]
    assert "yesterday's search" not in [x["keyword"] for x in r]
    first = r[0]
    hid = headline_id("https://pub.test/us6")
    assert first["article"] == {"id": hid, "slug": headline_slug(hid, "Us Search 6 story"), "headline": "Us Search 6 story", "image_url": None, "source": "headline"}
    assert first["traffic_label"] == "100,000+" and first["country"] == "US"
    reasons = {s["keyword"]: s["reason"] for s in page["skipped"]}
    assert reasons["no news search"] == "No news story for this search yet."
    assert page["rules"]["source"] == "trending" and page["rules"]["top_n"] == 10


async def test_top_n_and_countries_limit_the_list_and_low_scores_still_post(q):  # noqa: F811
    await use_trending(q, top_n=2)
    await q("PUT", "/countries/GB", json={"on": False})
    r = rows(await built(q))
    assert [x["keyword"] for x in r] == ["us search 6", "us search 2"]            # USA only, its top 2
    page = (await q("PUT", "/rules", json={"top_n": 4, "threshold": 100})).json()
    assert [x["keyword"] for x in rows(page)] == ["us search 6", "us search 2", "us search 4"]   # top 4 = 100K, 50K, 20K (no news: skipped), 10K; threshold ignored
    assert (await q("PUT", "/rules", json={"source": "everything"})).status_code == 422


async def test_trending_posts_link_to_the_websites_story_page(q):  # noqa: F811
    await use_trending(q)
    r = rows(await built(q))[0]
    send = await q.db[DIST_SENDS].find_one({"item_id": r["id"]})
    assert send["url"].startswith(f"https://site.test/news/{r['article']['slug']}?utm_source=")


async def test_a_stale_country_list_is_left_out(q):  # noqa: F811
    await use_trending(q)
    q.clock.now = T0 + timedelta(hours=4)                                            # collector stopped 4 hours ago
    assert rows(await built(q)) == []
