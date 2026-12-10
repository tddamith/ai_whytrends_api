from datetime import datetime, timezone

from scripts import batch_articles as b


class Fake:
    """Stands in for the API: records calls and answers like the real endpoints."""
    def __init__(self, quality=True, research="completed"):
        self.calls, self.quality, self.research = [], quality, research

    def call(self, method, path, body=None, params=None):
        self.calls.append((method, path))
        if path == "trends":
            if params["page"] > 1:
                return {"items": []}
            mk = lambda i, kw, cat, n=3: {"id": f"{i:024x}", "keyword": kw, "country": "US", "category": cat, "news_count": n, "approx_traffic_label": "1K+"}
            return {"items": [mk(1, "Alpha", "sports"), mk(2, "Beta", "sports"), mk(3, "Gamma", "sports"), mk(4, "Delta", "business"), mk(5, "Man dies in crash", "world"),
                              mk(6, "Epsilon", "other"), mk(7, "Zeta", "tech", n=1), mk(8, "alpha", "business")]}
        if path.startswith("research/") and method == "POST":
            return {"research_id": "a" * 24}
        if path.startswith("research/"):
            return {"status": self.research}
        if path == "keywords/research":
            return {}
        if path == "seo/generate":
            return {"id": "b" * 24}
        if path.endswith("quality-check"):
            return {"passed": self.quality, "fails": 0 if self.quality else 2, "checks": [] if self.quality else [{"label": "Too short", "status": "fail"}]}
        if path.startswith("seo/") and method == "GET":
            return {"generation": {"state": "done"}, "content": {"headline": "H", "word_count": 650}}
        if path.endswith("/publish"):
            return {"live": {"slug": "h"}}
        return {}


def test_picks_varied_substantial_topics():
    topics = b.pick_topics(Fake(), 10, per_category=2)
    names = [t["keyword"] for t in topics]
    assert names == ["Alpha", "Beta", "Delta"]       # 3rd sports capped, sensitive/other/thin/duplicate skipped


def test_dry_pipeline_stops_at_review_and_publish_needs_a_pass():
    f = Fake()
    r = b.process(f, {"id": "1" * 24, "keyword": "Alpha", "country": "US", "category": "sports"}, publish=False, when=None)
    assert r["state"] == "pending_review" and ("POST", f"seo/{'b' * 24}/publish") not in f.calls
    f = Fake()
    when = datetime(2027, 1, 1, tzinfo=timezone.utc)
    r = b.process(f, {"id": "1" * 24, "keyword": "Alpha", "country": "US", "category": "sports"}, publish=True, when=when)
    assert r["state"] == "scheduled" and r["slug"] == "h"
    f = Fake(quality=False)
    r = b.process(f, {"id": "1" * 24, "keyword": "Alpha", "country": "US", "category": "sports"}, publish=True, when=when)
    assert r["state"] == "pending_review" and r["failing"] == ["Too short"] and not any(c[1].endswith("/publish") for c in f.calls)


def test_incomplete_research_is_skipped_not_written():
    f = Fake(research="needs_review")
    r = b.process(f, {"id": "1" * 24, "keyword": "Alpha", "country": "US", "category": "sports"}, publish=True, when=None)
    assert "skipped" in r and ("POST", "seo/generate") not in f.calls
