import json

from app.modules.collector import metrics, normalize
from app.modules.collector.sources import gdelt, google_rss, rss
from tests.conftest import google_xml


def test_normalize_keyword():
    assert normalize_keyword("  “Hello,   World!” ") == "hello, world"
    assert normalize_keyword("ＡＢＣ") == "abc"            # NFKC
    assert normalize_keyword("!!!") == ""


normalize_keyword = normalize.normalize_keyword


def test_topic_id_is_deterministic_and_country_scoped():
    a = normalize.topic_id("US", "alpha")
    assert a == normalize.topic_id("us", "alpha") and len(a) == 24
    assert a != normalize.topic_id("GB", "alpha")


def test_parse_traffic_is_lower_bound_bucket():
    p = normalize.parse_traffic
    assert p("2,000+") == 2000 and p("500+") == 500 and p("1M+") == 1_000_000 and p("20K+") == 20_000
    assert p(None) is None and p("") is None


def test_category_is_heuristic():
    assert normalize.classify_category("Arsenal vs Chelsea", "premier league match") == "sports"
    assert normalize.classify_category("zzz qqq") == "other"


def test_growth_needs_enough_observations():
    snaps = [{"approx_traffic": t} for t in (1000, 2000)]
    assert metrics.compute_metrics(snaps, 3)["growth_status"] == "insufficient_data"
    m = metrics.compute_metrics([{"approx_traffic": t} for t in (1000, 1500, 2000)], 3)
    assert m["growth_pct"] == 100.0 and m["growth_status"] == "ok" and m["frequency"] == 3
    assert metrics.compute_metrics([{"approx_traffic": None}] * 4, 3)["growth_status"] == "no_traffic_data"


def test_google_parse_dedupes_and_keeps_country_metrics():
    items = google_rss.parse(google_xml(), "LK", "google_trends")
    assert [i.keyword for i in items] == ["alpha", "beta"]            # duplicate 'beta' dropped
    a = items[0]
    assert a.country == "LK" and a.approx_traffic == 2000 and a.traffic_label == "2,000+"
    assert len(a.news) == 2 and a.published_at.utcoffset().total_seconds() == 0
    assert a.source_url == "https://trends.google.com/trending/rss?geo=LK"


def test_gdelt_extracts_recurring_phrases_only():
    arts = [{"title": f"Heavy flooding hits Colombo district {i}", "url": f"https://x.test/{i}", "domain": "x.test",
             "seendate": "20261201T100000Z"} for i in range(4)]
    arts.append({"title": "Unrelated cooking tips", "url": "https://y.test/1", "domain": "y.test"})
    out = gdelt.parse(json.dumps({"articles": arts}).encode(), "LK", "gdelt")
    kws = [t.keyword.lower() for t in out]
    assert any("flooding hits colombo" in k for k in kws)
    assert not any("cooking" in k for k in kws)
    assert all(t.approx_traffic is None and t.mentions >= 3 for t in out)  # no invented traffic


def test_generic_rss_parse():
    xml = b"<rss><channel><item><title>Headline A</title><link>https://n.test/a</link><category>Sport</category></item></channel></rss>"
    out = rss.parse(xml, {"key": "bbc", "name": "BBC", "url": "https://f.test/x", "country": "GB"})
    assert out[0].keyword == "Headline A" and out[0].category == "Sport" and out[0].news[0]["source"] == "BBC"


def test_rss_url_validation_blocks_internal_hosts():
    import pytest
    from app.modules.collector.models import CollectorError
    for bad in ("http://127.0.0.1/x", "http://localhost/x", "file:///etc/passwd", "http://10.0.0.5/x"):
        with pytest.raises(CollectorError):
            rss.validate_feed_url(bad)
    rss.validate_feed_url("https://feeds.bbci.co.uk/news/world/rss.xml")
