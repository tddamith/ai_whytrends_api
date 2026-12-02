import csv
import io
import json

import httpx
import pytest

from app.core.config import get_settings
from app.core.database import KEYWORD_SNAPSHOTS, KEYWORDS, RESEARCH_REPORTS, TOPICS, utcnow
from app.modules.keywords import ads_client, classify, scoring, seeds
from app.modules.keywords.ads_client import AdsError
from tests.test_ai_layer import make_key

# ---------------------------------------------------------------------------------------------- fixtures
REPORT_ID = "a" * 24
TREND_ID = "b" * 24


def make_report(status="completed", **over):
    r = {
        "_id": REPORT_ID, "trend_id": TREND_ID, "topic": "rain", "trend_country": "LK", "status": status, "category": "Weather",
        "event": "Los Angeles storm and flash flood warnings", "event_location": "Los Angeles County, USA",
        "event_location_detail": {"name": "Los Angeles County", "country": "USA", "status": "grounded", "evidence": []},
        "entities": {"people": [], "organizations": [{"name": "National Weather Service", "source_ids": ["S1"], "article_ids": []}],
                     "locations": [{"name": "Pasadena", "source_ids": ["S1"], "article_ids": []}], "events": []},
        "verified_facts": [{"statement": "Flash flood warnings were issued for Los Angeles County on Monday.", "independent_sources": 2, "sources": []}],
        "single_source_facts": [{"statement": "About two thousand customers lost power in the San Fernando Valley.", "independent_sources": 1, "sources": []}],
        "sources": [{"used_for_analysis": True, "title": "Flash flood warnings issued for Los Angeles - A Daily", "publisher": "A Daily", "reliability": {"score": 63, "tier": "medium"}},
                    {"used_for_analysis": False, "title": "Ignored article", "publisher": "Z", "reliability": {"score": 20, "tier": "low"}}],
        "created_at": utcnow(),
    }
    r.update(over)
    return r


def idea(text, avg=None, comp="LOW", idx=10, months=12):
    if avg is None:
        return {"text": text}
    return {"text": text, "keywordIdeaMetrics": {"avgMonthlySearches": str(avg), "competition": comp, "competitionIndex": str(idx),
            "monthlySearchVolumes": [{"month": m, "year": "2026" if i < 11 else "2025", "monthlySearches": str(avg + i)} for i, m in enumerate(
                ["JANUARY", "FEBRUARY", "MARCH", "APRIL", "MAY", "JUNE", "JULY", "AUGUST", "SEPTEMBER", "OCTOBER", "NOVEMBER", "DECEMBER"][:months])],
            "lowTopOfPageBidMicros": "120000", "highTopOfPageBidMicros": "980000"}}


GOOGLE_RESULTS = [
    idea("los angeles rain", 12100, "LOW", 8), idea("los angeles weather", 90500, "HIGH", 71), idea("los angeles flash flood warning", 1600, "LOW", 5),
    idea("california flash floods", 2400, "MEDIUM", 33), idea("la rain forecast this week today", 590, "LOW", 4),
    idea("what is a flash flood warning", 8100, "LOW", 12), idea("buy rain boots los angeles", 720, "HIGH", 80),
    idea("rain", 450000, "MEDIUM", 40), idea("national weather service los angeles", 22200, "LOW", 9), idea("pizza delivery near me", 673000, "HIGH", 95),
    idea("rare unknown phrase los angeles storm", None),
]


@pytest.fixture(autouse=True)
def _ads_env(monkeypatch):
    s = get_settings()
    for k, v in dict(google_ads_developer_token="dev-token-SECRET", google_ads_client_id="client-id", google_ads_client_secret="client-secret-SECRET",
                     google_ads_refresh_token="refresh-SECRET", google_ads_customer_id="123-456-7890", google_ads_login_customer_id="", google_ads_api_version="v19").items():
        monkeypatch.setattr(s, k, v)
    ads_client._token.update(value=None, expires=0.0)
    monkeypatch.setattr(ads_client, "_transport", None)


def ads_transport(handler):
    return httpx.MockTransport(handler)


def good_handler(results=None, calls=None):
    def h(req: httpx.Request):
        if calls is not None:
            calls.append(req)
        if str(req.url) == ads_client.TOKEN_URL:
            return httpx.Response(200, json={"access_token": "at-123", "expires_in": 3600})
        return httpx.Response(200, json={"results": results if results is not None else GOOGLE_RESULTS})
    return h


# ---------------------------------------------------------------------------------------------- ads client
def test_request_uses_google_constants_and_caps_seeds():
    body = ads_client.build_request([f"k{i}" for i in range(30)], "US", 1000, 100)
    assert body["language"] == "languageConstants/1000" and body["geoTargetConstants"] == ["geoTargetConstants/2840"]
    assert body["keywordPlanNetwork"] == "GOOGLE_SEARCH" and len(body["keywordSeed"]["keywords"]) == 20 and body["includeAdultKeywords"] is False
    with pytest.raises(AdsError) as e:
        ads_client.build_request(["x"], "ZZ", 1000, 10)
    assert e.value.code == "bad_request"


def test_all_thirteen_default_countries_have_geo_targets_and_languages():
    for c in ["US", "GB", "LK", "IN", "AU", "CA", "DE", "JP", "BR", "SG", "FR", "PK", "AE"]:
        assert c in ads_client.GEO_TARGETS and ads_client.DEFAULT_LANGUAGE[c] in ads_client.LANGUAGES


def test_parse_idea_keeps_google_values_exactly_and_never_invents():
    p = ads_client.parse_idea(idea("los angeles rain", 12100, "LOW", 8))
    m = p["metrics"]
    assert m["avg_monthly_searches"] == 12100 and m["competition"] == "LOW" and m["competition_index"] == 8
    assert m["low_top_of_page_bid_micros"] == 120000 and len(m["monthly_search_volumes"]) == 12
    assert m["monthly_search_volumes"] == sorted(m["monthly_search_volumes"], key=lambda v: (v["year"], v["month"]))   # chronological
    assert ads_client.parse_idea({"text": "no metrics"})["metrics"] is None                                          # absent -> None, not 0
    partial = ads_client.parse_idea({"text": "x", "keywordIdeaMetrics": {"competition": "UNSPECIFIED"}})["metrics"]
    assert partial["avg_monthly_searches"] is None and partial["competition"] is None and partial["competition_index"] is None and partial["monthly_search_volumes"] == []
    assert ads_client.parse_idea({"text": "  "}) is None


async def test_generate_ideas_sends_correct_request_and_reuses_token(monkeypatch):
    calls = []
    monkeypatch.setattr(ads_client, "_transport", ads_transport(good_handler(calls=calls)))
    monkeypatch.setattr(get_settings(), "google_ads_login_customer_id", "987-654-3210")
    ideas = await ads_client.generate_ideas(["los angeles rain", "storm"], "US", 1000)
    await ads_client.generate_ideas(["storm"], "GB", 1000)
    api = [c for c in calls if "googleads" in str(c.url)]
    assert str(api[0].url) == "https://googleads.googleapis.com/v19/customers/1234567890:generateKeywordIdeas"
    h = api[0].headers
    assert h["authorization"] == "Bearer at-123" and h["developer-token"] == "dev-token-SECRET" and h["login-customer-id"] == "9876543210"
    body = json.loads(api[0].content)
    assert body["keywordSeed"]["keywords"] == ["los angeles rain", "storm"] and body["geoTargetConstants"] == ["geoTargetConstants/2840"]
    assert json.loads(api[1].content)["geoTargetConstants"] == ["geoTargetConstants/2826"]
    assert sum(1 for c in calls if str(c.url) == ads_client.TOKEN_URL) == 1            # access token cached
    assert len(ideas) == len(GOOGLE_RESULTS) and ideas[0]["metrics"]["avg_monthly_searches"] == 12100


async def test_unconfigured_raises_without_any_network(monkeypatch):
    monkeypatch.setattr(get_settings(), "google_ads_developer_token", "")
    monkeypatch.setattr(ads_client, "_transport", ads_transport(lambda r: pytest.fail("network must not be touched")))
    with pytest.raises(AdsError) as e:
        await ads_client.generate_ideas(["x"], "US", 1000)
    assert e.value.code == "not_configured"


@pytest.mark.parametrize("status,code", [(403, "access"), (400, "bad_request")])
async def test_permanent_errors_map_to_codes_and_do_not_leak_secrets(monkeypatch, status, code):
    def h(req):
        if str(req.url) == ads_client.TOKEN_URL:
            return httpx.Response(200, json={"access_token": "at", "expires_in": 3600})
        return httpx.Response(status, json={"error": {"message": "x" * 500 + " dev-token-SECRET", "status": "PERMISSION_DENIED"}})
    monkeypatch.setattr(ads_client, "_transport", ads_transport(h))
    with pytest.raises(AdsError) as e:
        await ads_client.generate_ideas(["x"], "US", 1000)
    assert e.value.code == code and len(str(e.value)) < 420 and "dev-token-SECRET" not in str(e.value) and "refresh-SECRET" not in str(e.value)


async def test_oauth_failure_is_an_auth_error(monkeypatch):
    monkeypatch.setattr(ads_client, "_transport", ads_transport(lambda r: httpx.Response(400, json={"error": "invalid_grant"})))
    with pytest.raises(AdsError) as e:
        await ads_client.generate_ideas(["x"], "US", 1000)
    assert e.value.code == "auth" and "refresh-SECRET" not in str(e.value)


async def test_401_refreshes_token_once_then_succeeds(monkeypatch):
    state = {"api": 0, "tokens": 0}

    def h(req):
        if str(req.url) == ads_client.TOKEN_URL:
            state["tokens"] += 1
            return httpx.Response(200, json={"access_token": f"at-{state['tokens']}", "expires_in": 3600})
        state["api"] += 1
        return httpx.Response(401, json={"error": {"message": "expired"}}) if state["api"] == 1 else httpx.Response(200, json={"results": [idea("a b", 10)]})
    monkeypatch.setattr(ads_client, "_transport", ads_transport(h))
    assert len(await ads_client.generate_ideas(["a"], "US", 1000)) == 1 and state["tokens"] == 2


async def test_rate_limit_is_retried_then_succeeds_and_persistent_failure_gives_up(monkeypatch):
    async def no_sleep(_):
        return None
    monkeypatch.setattr(ads_client, "_sleep", no_sleep)
    seq = iter([429, 503, 200])

    def h(req):
        if str(req.url) == ads_client.TOKEN_URL:
            return httpx.Response(200, json={"access_token": "at", "expires_in": 3600})
        s = next(seq)
        return httpx.Response(s, json={"results": [idea("a b", 5)]} if s == 200 else {"error": {"message": "busy"}})
    monkeypatch.setattr(ads_client, "_transport", ads_transport(h))
    assert len(await ads_client.generate_ideas(["a"], "US", 1000)) == 1
    monkeypatch.setattr(ads_client, "_transport", ads_transport(lambda r: httpx.Response(200, json={"access_token": "at", "expires_in": 3600}) if str(r.url) == ads_client.TOKEN_URL else httpx.Response(429, json={})))
    with pytest.raises(AdsError) as e:
        await ads_client.generate_ideas(["a"], "US", 1000)
    assert e.value.code == "rate_limited"


# ---------------------------------------------------------------------------------------------- seeds / classification / scoring
def test_seeds_use_only_verified_material_and_flag_generated_ones():
    ss = seeds.build_seeds(make_report())
    by = {s["keyword"]: s for s in ss}
    assert by["rain"]["origin"] == "report_topic" and by["rain"]["generated"] is False
    assert by["Los Angeles County"]["origin"] == "report_entity" and by["National Weather Service"]["generated"] is False and by["Pasadena"]["origin"] == "report_entity"
    assert "Flash flood warnings issued for Los Angeles" in by and by["Flash flood warnings issued for Los Angeles"]["origin"] == "report_headline"   # publisher suffix stripped
    assert by["Los Angeles County rain"]["generated"] is True and by["Los Angeles County rain"]["origin"] == "generated_combo"
    assert by["why is rain trending"]["origin"] == "generated_question" and all(s["generated"] for s in ss if s["origin"].startswith("generated_"))
    assert not any("Ignored" in s["keyword"] for s in ss)                                     # unused source headline not used
    assert len({seeds.norm(s["keyword"]) for s in ss}) == len(ss)                              # deduped


def test_unverified_location_and_unused_sources_never_seed_keywords():
    r = make_report(event_location=None, event_location_detail={"name": None, "country": None, "status": "unverified", "evidence": []})
    ss = seeds.build_seeds(r)
    assert not any("Los Angeles County" in s["keyword"] for s in ss)


def test_google_seed_list_is_capped_and_excludes_questions():
    r = make_report()
    r["entities"]["people"] = [{"name": f"Person Number{i}", "source_ids": [], "article_ids": []} for i in range(10)]
    g = seeds.for_google(seeds.build_seeds(r, extra=[f"extra term {i}" for i in range(10)]))
    assert len(g) <= 20 and not any(k.startswith(("who is", "what happened", "why is")) for k in g)


def test_extra_seeds_are_sanitised():
    ss = seeds.build_seeds(make_report(), extra=["  <script>alert(1)</script> rain  ", "=cmd|' /C calc'!A0"])
    for s in ss:
        assert "<" not in s["keyword"] and ">" not in s["keyword"]


@pytest.mark.parametrize("kw,shape,intent", [
    ("los angeles rain", "head", "informational"), ("what is a flash flood warning", "question", "informational"), ("will it rain in los angeles tomorrow?", "question", "informational"),
    ("los angeles flash flood warning map today", "long_tail", "informational"), ("buy rain boots los angeles", "long_tail", "commercial"), ("buy rain boots", "head", "commercial"), ("best umbrella for heavy rain", "long_tail", "commercial"),
    ("a daily login", "head", "navigational"), ("bayern vs hertha", "head", "informational"),
])
def test_shape_and_intent_rules(kw, shape, intent):
    assert classify.shape(kw) == shape
    assert classify.intent(kw, {"A Daily"})[0] == intent


def test_publisher_name_in_keyword_is_navigational():
    assert classify.intent("a daily weather", {"A Daily"})[0] == "navigational"


def test_relevance_prefers_story_keywords():
    r = make_report()
    terms, phrases = seeds.story_terms(r), scoring.story_phrases(r)
    hi, _ = scoring.relevance("los angeles county flash flood warning", terms, phrases, False)
    lo, _ = scoring.relevance("pizza delivery near me", terms, phrases, False)
    assert hi >= 60 and lo <= 10


def test_opportunity_exists_only_with_google_metrics_and_behaves_monotonically():
    assert scoring.opportunity(None, 90, "informational", "event_country") == (None, None)
    assert scoring.opportunity({"avg_monthly_searches": None, "competition": "LOW"}, 90, "informational", "other") == (None, None)
    m = lambda v, c: {"avg_monthly_searches": v, "competition": c}  # noqa: E731
    base, _ = scoring.opportunity(m(1000, "MEDIUM"), 80, "informational", "other")
    assert scoring.opportunity(m(50000, "MEDIUM"), 80, "informational", "other")[0] > base                 # more volume
    assert scoring.opportunity(m(1000, "LOW"), 80, "informational", "other")[0] > base > scoring.opportunity(m(1000, "HIGH"), 80, "informational", "other")[0]
    assert scoring.opportunity(m(1000, "MEDIUM"), 80, "informational", "event_country")[0] > base            # country relevance
    assert scoring.opportunity(m(1000, "MEDIUM"), 80, "navigational", "other")[0] < base                      # navigational intent
    assert scoring.opportunity(m(1000, "MEDIUM"), 95, "informational", "other")[0] > base                     # relevance


def test_event_country_resolution():
    assert scoring.event_country(make_report()) == "US"
    assert scoring.event_country(make_report(event_location_detail={"name": "X", "country": "Atlantis", "status": "grounded", "evidence": []})) is None
    assert scoring.country_signal("US", make_report()) == "event_country" and scoring.country_signal("LK", make_report()) == "trend_country" and scoring.country_signal("DE", make_report()) == "other"


# ---------------------------------------------------------------------------------------------- API
@pytest.fixture
async def kc(tclient):
    await tclient.db[RESEARCH_REPORTS].insert_one(make_report())
    tclient.h = {"X-API-Key": await make_key(tclient.db, "keywords:read keywords:research keywords:select")}
    tclient.ro = {"X-API-Key": await make_key(tclient.db, "keywords:read")}
    return tclient


async def run_research(c, **body):
    r = await c.post("/api/v1/keywords/research", headers=c.h, json={"research_id": REPORT_ID, "geo": "US", **body})
    assert r.status_code == 200, r.text
    return r.json()


async def test_research_requires_a_completed_report_and_valid_input(kc):
    h = kc.h
    assert (await kc.post("/api/v1/keywords/research", headers=h, json={"research_id": "0" * 24})).status_code == 404
    for st in ("needs_review", "partial", "failed", "running"):
        await kc.db[RESEARCH_REPORTS].update_one({"_id": REPORT_ID}, {"$set": {"status": st}})
        r = await kc.post("/api/v1/keywords/research", headers=h, json={"research_id": REPORT_ID})
        assert r.status_code == 409 and st in r.json()["detail"]
    await kc.db[RESEARCH_REPORTS].update_one({"_id": REPORT_ID}, {"$set": {"status": "completed"}})
    assert (await kc.post("/api/v1/keywords/research", headers=h, json={"research_id": REPORT_ID, "geo": "ZZ"})).status_code == 422
    assert (await kc.post("/api/v1/keywords/research", headers=h, json={"research_id": REPORT_ID, "geo": "US", "language": "xx"})).status_code == 422
    assert (await kc.post("/api/v1/keywords/research", headers=h, json={"research_id": "bad"})).status_code == 422
    assert (await kc.post("/api/v1/keywords/research", headers=kc.ro, json={"research_id": REPORT_ID})).status_code == 403


async def test_without_google_credentials_nothing_has_metrics_and_nothing_is_invented(kc, monkeypatch):
    monkeypatch.setattr(get_settings(), "google_ads_developer_token", "")
    monkeypatch.setattr(ads_client, "_transport", ads_transport(lambda r: pytest.fail("no network without credentials")))
    run = await run_research(kc)
    ads = next(p for p in run["providers"] if p["name"] == "google_ads_keyword_planner")
    assert ads["status"] == "not_configured" and next(p for p in run["providers"] if p["name"] == "google_trends_api")["status"] == "not_configured"
    assert run["counts"]["with_google_metrics"] == 0 and run["counts"]["generated_suggestions_without_metrics"] > 0 and run["recommendation_basis"] == "relevance_only"
    items = (await kc.get("/api/v1/keywords?research_id=" + REPORT_ID, headers=kc.h)).json()["items"]
    assert items and all(i["metrics"] is None and i["google_metrics"] is False and i["opportunity_score"] is None for i in items)
    assert all(i["ai_generated"] for i in items if i["origin"].startswith("generated_"))
    opp = (await kc.get("/api/v1/keywords/opportunities?research_id=" + REPORT_ID, headers=kc.h)).json()
    assert opp["metrics_available"] is False and opp["ranked_by"] == "relevance" and "No Google search metrics" in opp["note"]
    assert (await kc.get("/api/v1/keywords?kind=google", headers=kc.h)).json()["total"] == 0


async def test_trends_rss_fallback_adds_related_topics_without_volume(kc, monkeypatch):
    monkeypatch.setattr(get_settings(), "google_ads_developer_token", "")
    now = utcnow()
    await kc.db[TOPICS].insert_many([
        {"_id": "1" * 24, "keyword": "Los Angeles weather", "normalized_keyword": "los angeles weather", "country": "US", "last_seen": now, "approx_traffic": 5000, "approx_traffic_label": "5000+"},
        {"_id": "2" * 24, "keyword": "football score", "normalized_keyword": "football score", "country": "US", "last_seen": now, "approx_traffic": 100, "approx_traffic_label": "100+"},
        {"_id": "3" * 24, "keyword": "Los Angeles rain", "normalized_keyword": "los angeles rain", "country": "GB", "last_seen": now}])
    run = await run_research(kc)
    assert any(p["name"] == "trends_rss_fallback" for p in run["providers"]) and run["counts"]["trends_rss_candidates"] >= 1
    items = (await kc.get("/api/v1/keywords?kind=trends_rss", headers=kc.h)).json()["items"]
    assert [i["keyword"] for i in items] == ["Los Angeles weather"]                              # related, same country only
    assert items[0]["metrics"] is None and items[0]["google_metrics"] is False and items[0]["trend_signal"]["approx_traffic"] == 5000
    assert "Not monthly search volume" in items[0]["trend_signal"]["note"]
    assert (await run_research(kc, include_rss_fallback=False))["counts"]["trends_rss_candidates"] == 0


async def test_google_metrics_are_stored_verbatim_and_distinguished_from_suggestions(kc, monkeypatch):
    monkeypatch.setattr(ads_client, "_transport", ads_transport(good_handler()))
    run = await run_research(kc)
    assert next(p for p in run["providers"] if p["name"] == "google_ads_keyword_planner")["status"] == "ok" and run["recommendation_basis"] == "google_metrics"
    items = {i["keyword"]: i for i in (await kc.get("/api/v1/keywords?page_size=200", headers=kc.h)).json()["items"]}
    la = items["los angeles rain"]
    assert la["google_metrics"] and la["metrics"]["avg_monthly_searches"] == 12100 and la["metrics"]["competition"] == "LOW" and la["metrics"]["competition_index"] == 8
    assert la["metrics_source"] == "google_ads_keyword_planner" and la["geo"] == "US" and la["language"] == "en" and la["research_date"]
    # every number we show for a Google keyword is exactly what Google returned
    returned = {i["text"]: i for i in GOOGLE_RESULTS}
    for k, i in items.items():
        if i["google_metrics"]:
            assert int(returned[k]["keywordIdeaMetrics"]["avgMonthlySearches"]) == i["metrics"]["avg_monthly_searches"]
        else:
            assert i["metrics"] is None and i["opportunity_score"] is None
    # generated seeds Google did not return stay metric-free and flagged
    gen = items["why is rain trending"]
    assert gen["google_metrics"] is False and gen["ai_generated"] is True and gen["metrics"] is None and gen["classification"] == "question"
    assert items["rare unknown phrase los angeles storm"]["metrics"] is None                    # Google returned it without metrics -> none shown
    assert "pizza delivery near me" not in items                                                   # unrelated idea dropped
    assert run["counts"]["low_relevance_ideas_dropped"] >= 1
    # classification + intent
    assert items["buy rain boots los angeles"]["intent"] == "commercial" and items["what is a flash flood warning"]["classification"] == "question"
    assert items["la rain forecast this week today"]["classification"] == "long_tail" and items["national weather service los angeles"]["intent"] == "informational"
    # recommendation: one primary, <=5 secondary, driven by metrics; questions never primary
    primary = [i for i in items.values() if i["classification"] == "primary"]
    secondary = [i for i in items.values() if i["classification"] == "secondary"]
    assert len(primary) == 1 and 1 <= len(secondary) <= 5 and primary[0]["recommended"] and primary[0]["opportunity_score"] is not None
    assert primary[0]["opportunity_score"] >= max(i["opportunity_score"] or 0 for i in secondary)   # metric-less seeds have no score and rank after scored ones
    assert run["primary"] == primary[0]["keyword"] and primary[0]["relevance"] >= scoring.MIN_RECOMMEND_RELEVANCE
    top = (await kc.get("/api/v1/keywords/opportunities?research_id=" + REPORT_ID, headers=kc.h)).json()
    scores = [i["opportunity_score"] for i in top["items"]]
    assert top["metrics_available"] and scores == sorted(scores, reverse=True) and "advertiser competition" in top["note"]


async def test_event_country_matches_get_a_higher_score_than_other_countries(kc, monkeypatch):
    monkeypatch.setattr(ads_client, "_transport", ads_transport(good_handler()))
    await run_research(kc, geo="US")
    await run_research(kc, geo="GB")
    us = (await kc.get("/api/v1/keywords?geo=US&q=los angeles rain", headers=kc.h)).json()["items"][0]
    gb = (await kc.get("/api/v1/keywords?geo=GB&q=los angeles rain", headers=kc.h)).json()["items"][0]
    assert us["country_signal"] == "event_country" and gb["country_signal"] == "other" and us["opportunity_score"] > gb["opportunity_score"]


async def test_google_failure_degrades_to_suggestions_with_clear_status(kc, monkeypatch):
    monkeypatch.setattr(ads_client, "_transport", ads_transport(lambda r: httpx.Response(200, json={"access_token": "t", "expires_in": 3600}) if str(r.url) == ads_client.TOKEN_URL
                                                                else httpx.Response(403, json={"error": {"message": "developer token is not approved"}})))
    run = await run_research(kc)
    ads = next(p for p in run["providers"] if p["name"] == "google_ads_keyword_planner")
    assert ads["status"] == "error" and ads["code"] == "access" and "not approved" in ads["message"]
    assert run["counts"]["with_google_metrics"] == 0 and run["counts"]["keywords"] > 0


async def test_list_filters_sorting_and_pagination(kc, monkeypatch):
    monkeypatch.setattr(ads_client, "_transport", ads_transport(good_handler()))
    await run_research(kc)
    g = lambda qs: kc.get("/api/v1/keywords?" + qs, headers=kc.h)  # noqa: E731
    total = (await g("")).json()["total"]
    assert (await g("kind=google")).json()["total"] + (await g("kind=generated")).json()["total"] + (await g("kind=trends_rss")).json()["total"] == total
    assert all(i["intent"] == "commercial" for i in (await g("intent=commercial")).json()["items"])
    assert {i["classification"] for i in (await g("classification=question")).json()["items"]} == {"question"}
    assert all(i["metrics"]["avg_monthly_searches"] >= 10000 for i in (await g("min_volume=10000")).json()["items"])
    assert all("flood" in i["keyword"] for i in (await g("q=flood")).json()["items"])
    assert (await g("q=.*")).json()["total"] == 0                                                   # regex chars are literal
    vols = [i["metrics"]["avg_monthly_searches"] for i in (await g("kind=google&sort=avg_monthly_searches&order=desc")).json()["items"]]
    assert vols == sorted(vols, reverse=True)
    p1, p2 = (await g("page_size=5&page=1")).json(), (await g("page_size=5&page=2")).json()
    assert {i["id"] for i in p1["items"]}.isdisjoint({i["id"] for i in p2["items"]}) and p1["pages"] >= 2
    assert (await g("sort=$where")).status_code == 422 and (await g("intent=bogus")).status_code == 422 and (await g("page_size=9999")).status_code == 422
    assert (await kc.get("/api/v1/keywords")).status_code == 401


async def test_history_returns_google_monthly_volumes_and_dedupes_snapshots(kc, monkeypatch):
    monkeypatch.setattr(ads_client, "_transport", ads_transport(good_handler()))
    await run_research(kc)
    await run_research(kc)                                                                           # same day again
    k = (await kc.get("/api/v1/keywords?q=los angeles rain&kind=google", headers=kc.h)).json()["items"][0]
    h = (await kc.get(f"/api/v1/keywords/history/{k['id']}", headers=kc.h)).json()
    assert h["available"] and len(h["monthly_search_volumes"]) == 12 and h["monthly_search_volumes"][0]["searches"] is not None
    assert len(h["snapshots"]) == 1 and h["snapshots"][0]["avg_monthly_searches"] == 12100
    assert await kc.db[KEYWORDS].count_documents({"normalized": "los angeles rain"}) == 1             # re-running does not duplicate keywords
    gen = (await kc.get("/api/v1/keywords?kind=generated", headers=kc.h)).json()["items"][0]
    nh = (await kc.get(f"/api/v1/keywords/history/{gen['id']}", headers=kc.h)).json()
    assert nh["available"] is False and nh["monthly_search_volumes"] == [] and "No Google metrics" in nh["note"]
    assert (await kc.get("/api/v1/keywords/history/" + "0" * 24, headers=kc.h)).status_code == 404
    assert (await kc.get(f"/api/v1/keywords/{k['id']}", headers=kc.h)).json()["metrics"]["avg_monthly_searches"] == 12100


async def test_selection_primary_is_exclusive_secondary_is_not_and_survives_reruns(kc, monkeypatch):
    monkeypatch.setattr(ads_client, "_transport", ads_transport(good_handler()))
    await run_research(kc)
    items = (await kc.get("/api/v1/keywords?kind=google&page_size=50", headers=kc.h)).json()["items"]
    a, b, c = [i for i in items if i["classification"] != "question"][:3]
    sel = lambda kid, role, h=None: kc.post(f"/api/v1/keywords/{kid}/selection", headers=h or kc.h, json={"role": role})  # noqa: E731
    assert (await sel(a["id"], "primary")).json()["selection"] == "primary"
    assert (await sel(b["id"], "primary")).json()["selection"] == "primary"
    assert (await sel(c["id"], "secondary")).json()["selection"] == "secondary"
    chosen = {i["id"]: i["selection"] for i in (await kc.get("/api/v1/keywords?selection=primary", headers=kc.h)).json()["items"]}
    assert chosen == {b["id"]: "primary"}                                                           # choosing b un-chose a
    await run_research(kc)                                                                           # re-run keeps the person's choices
    assert (await kc.get(f"/api/v1/keywords/{b['id']}", headers=kc.h)).json()["selection"] == "primary"
    assert (await sel(b["id"], "none")).json()["selection"] is None
    q = next(i for i in items if i["classification"] == "question")
    assert (await sel(q["id"], "primary")).status_code == 422 and (await sel(q["id"], "secondary")).status_code == 200
    assert (await sel(a["id"], "primary", kc.ro)).status_code == 403 and (await sel(a["id"], "king")).status_code == 422


async def test_csv_export_distinguishes_sources_and_blocks_formula_injection(kc, monkeypatch):
    monkeypatch.setattr(ads_client, "_transport", ads_transport(good_handler(GOOGLE_RESULTS + [idea("=HYPERLINK(\"http://evil.test\",\"click\") los angeles rain", 900, "LOW", 3),
                                                                                                    idea("+cmd los angeles storm", 300, "LOW", 3)])))
    await run_research(kc, extra_seeds=["@SUM(1+1) los angeles"])
    r = await kc.get(f"/api/v1/keywords/export?research_id={REPORT_ID}", headers=kc.h)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv") and "attachment" in r.headers["content-disposition"]
    rows = list(csv.reader(io.StringIO(r.text)))
    head, body = rows[0], rows[1:]
    assert head[:4] == ["keyword", "data_source", "avg_monthly_searches", "ad_competition"] and len(body) > 5
    sources = {row[1] for row in body}
    assert {"Google Ads Keyword Planner", "Generated suggestion (no volume)"} <= sources
    for row in body:
        assert row[0][:1] not in ("=", "+", "-", "@", "\t", "\r"), row[0]                          # formula injection neutralised
        assert (row[2] != "") == (row[1] == "Google Ads Keyword Planner")                          # volume only on Google rows
    assert any(row[0].startswith("'=") or row[0].startswith("'+") for row in body)
    assert (await kc.get("/api/v1/keywords/export?kind=google&research_id=" + REPORT_ID, headers=kc.h)).text.count("Generated suggestion") == 0
    assert (await kc.get("/api/v1/keywords/export", headers={"X-API-Key": "nope"})).status_code == 401


async def test_single_generic_word_is_not_recommended_when_specific_keywords_exist(kc, monkeypatch):
    monkeypatch.setattr(ads_client, "_transport", ads_transport(good_handler()))
    await run_research(kc)
    items = {i["keyword"]: i for i in (await kc.get("/api/v1/keywords?page_size=200", headers=kc.h)).json()["items"]}
    assert items["rain"]["google_metrics"] and items["rain"]["metrics"]["avg_monthly_searches"] == 450000      # biggest volume...
    assert items["rain"]["classification"] != "primary" and not items["rain"]["recommended"]                   # ...but too broad to recommend
    primary = next(i for i in items.values() if i["classification"] == "primary")
    assert len(primary["keyword"].split()) >= 2
    assert all(len(i["keyword"].split()) >= 2 for i in items.values() if i["recommended"])


async def test_without_metrics_the_primary_is_also_multi_word(kc, monkeypatch):
    monkeypatch.setattr(get_settings(), "google_ads_developer_token", "")
    run = await run_research(kc)
    assert run["recommendation_basis"] == "relevance_only" and len(run["primary"].split()) >= 2
