"""Keyword research orchestration: seeds -> Google Ads ideas (real metrics) -> classify -> score -> persist.
Distinguishes, on every keyword: Google-returned metrics vs generated suggestions vs Trends-RSS signals."""
import hashlib
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from app.core.config import get_settings
from app.core.database import KEYWORD_RUNS, KEYWORD_SNAPSHOTS, KEYWORDS, TOPICS, utcnow
from app.modules.keywords import ads_client, classify, scoring
from app.modules.keywords.seeds import build_seeds, for_google, norm, story_terms
from app.modules.news.service import normalize_url  # noqa: F401  (kept for symmetry with other modules)

METRICS_SOURCE = "google_ads_keyword_planner"
MAX_SECONDARY = 5
MIN_IDEA_RELEVANCE = 15


def kw_id(research_id: str, geo: str, language: str, normalized: str) -> str:
    return hashlib.sha1(f"{research_id}|{geo}|{language}|{normalized}".encode()).hexdigest()[:24]


async def trends_rss_candidates(db, terms: List[str], phrases: List[str], geo: str) -> List[Dict[str, Any]]:
    """Fallback discovery from the Phase 2 Trending Now data. These carry NO search volume: only the feed's lower-bound traffic bucket."""
    since = utcnow() - timedelta(days=7)
    wanted = set(terms) | {w for p in phrases for w in p.split() if len(w) > 3}
    out = []
    for t in await db[TOPICS].find({"country": geo, "last_seen": {"$gte": since}}).limit(500).to_list(length=500):
        if set(t["normalized_keyword"].split()) & wanted:
            out.append({"keyword": t["keyword"], "trend_signal": {"approx_traffic": t.get("approx_traffic"), "approx_traffic_label": t.get("approx_traffic_label"),
                                                                    "last_seen": t["last_seen"].isoformat() if isinstance(t.get("last_seen"), datetime) else None,
                                                                    "note": "Lower-bound bucket from Google Trends 'Trending Now' RSS. Not monthly search volume."}})
    return out[:20]


async def run(db, report: Dict[str, Any], *, geo: str, language: str, language_id: int, include_rss_fallback: bool, extra_seeds: List[str]) -> Dict[str, Any]:
    s, now = get_settings(), utcnow()
    run_id = hashlib.sha1(f"{report['_id']}{geo}{language}{now.isoformat()}".encode()).hexdigest()[:24]
    seeds = build_seeds(report, extra_seeds)
    seed_by_norm = {norm(x["keyword"]): x for x in seeds}
    terms, phrases = story_terms(report), scoring.story_phrases(report)
    publishers = {x.get("publisher") for x in report.get("sources", []) if x.get("used_for_analysis")} - {None}

    providers: List[Dict[str, Any]] = []
    ideas: List[Dict[str, Any]] = []
    try:
        ideas = await ads_client.generate_ideas(for_google(seeds), geo, language_id)
        providers.append({"name": "google_ads_keyword_planner", "status": "ok", "message": f"{len(ideas)} ideas returned by Google"})
    except ads_client.AdsError as e:
        providers.append({"name": "google_ads_keyword_planner", "status": "not_configured" if e.code == "not_configured" else "error", "code": e.code,
                          "message": str(e)})
    providers.append({"name": "google_trends_api", "status": "not_configured",
                      "message": "No official Google Trends API access is configured; no data was requested or estimated."})

    docs: Dict[str, Dict[str, Any]] = {}

    def put(text: str, **fields: Any) -> None:
        n = norm(text)
        if n and n not in docs:
            docs[n] = {"keyword": text.strip(), "normalized": n, "metrics": None, "metrics_source": None, "trend_signal": None, "origin": "generated", "ai_generated": False,
                       "seed_origin": None, "seed_why": None, **fields}

    for i in ideas:
        sd = seed_by_norm.get(norm(i["keyword"]))
        put(i["keyword"], origin="google_ads_idea", metrics=i["metrics"], metrics_source=METRICS_SOURCE if i["metrics"] else None,
            seed_origin=sd["origin"] if sd else None, seed_why=sd["why"] if sd else None)
    for sd in seeds:                                   # seeds Google did not return stay as suggestions WITHOUT metrics
        put(sd["keyword"], origin=sd["origin"], ai_generated=sd["generated"], seed_origin=sd["origin"], seed_why=sd["why"])
    used_rss = False
    if include_rss_fallback and (providers[0]["status"] != "ok" or not ideas):
        for c in await trends_rss_candidates(db, terms, phrases, geo):
            put(c["keyword"], origin="google_trends_rss", trend_signal=c["trend_signal"])
        used_rss = True
        providers.append({"name": "trends_rss_fallback", "status": "used", "message": "Related Trending Now topics added as candidates (no search volume)."})

    out, dropped = [], 0
    for n, d in docs.items():
        is_seed = n in seed_by_norm
        rel, sig = scoring.relevance(d["keyword"], terms, phrases, is_seed)
        if d["origin"] == "google_ads_idea" and not is_seed and rel < MIN_IDEA_RELEVANCE:
            dropped += 1                               # Google returns loosely related ideas; keep only those tied to the story
            continue
        it, rule = classify.intent(d["keyword"], publishers)
        csig = scoring.country_signal(geo, report)
        opp, br = scoring.opportunity(d["metrics"], rel, it, csig)
        d.update(research_id=report["_id"], trend_id=report["trend_id"], geo=geo, language=language, language_id=language_id, intent=it, intent_rule=rule,
                 shape=classify.shape(d["keyword"]), relevance=rel, relevance_signals=sig, opportunity_score=opp, score_breakdown=br, country_signal=csig,
                 research_date=now, run_id=run_id, _id=kw_id(report["_id"], geo, language, n))
        out.append(d)

    # ---- recommendation: primary + secondaries from relevant, non-question keywords; Google-metric keywords rank by opportunity
    pool = sorted([d for d in out if d["shape"] != "question" and d["relevance"] >= scoring.MIN_RECOMMEND_RELEVANCE],
                  key=lambda d: (d["opportunity_score"] is not None, d["opportunity_score"] or 0, d["relevance"]), reverse=True)
    # a single generic word ("rain") is too broad to recommend for a specific story when multi-word candidates exist
    pool = [d for d in pool if len(d["keyword"].split()) >= 2] or pool
    basis = "google_metrics" if any(d["opportunity_score"] is not None for d in pool) else "relevance_only"
    head_pool = [d for d in pool if d["shape"] == "head"] or pool
    primary = head_pool[0] if head_pool else None
    secondary = [d for d in pool if d is not primary and d["shape"] == "head"][:MAX_SECONDARY]
    for d in out:
        d["recommended"] = d is primary or d in secondary
        d["classification"] = ("primary" if d is primary else "secondary" if d in secondary else "question" if d["shape"] == "question"
                               else "long_tail" if d["shape"] == "long_tail" else "other")
        d["recommendation_basis"] = basis if d["recommended"] else None

    for d in out:
        doc = {k: v for k, v in d.items() if k != "_id"}
        await db[KEYWORDS].update_one({"_id": d["_id"]}, {"$set": doc, "$setOnInsert": {"selection": None, "created_at": now}}, upsert=True)
        if d["metrics"]:
            await db[KEYWORD_SNAPSHOTS].update_one({"keyword_id": d["_id"], "day": now.strftime("%Y-%m-%d")}, {"$set": {
                "keyword_id": d["_id"], "day": now.strftime("%Y-%m-%d"), "research_date": now, "avg_monthly_searches": d["metrics"]["avg_monthly_searches"],
                "competition": d["metrics"]["competition"], "competition_index": d["metrics"]["competition_index"]}}, upsert=True)
    counts = {"keywords": len(out), "with_google_metrics": sum(1 for d in out if d["metrics"]), "generated_suggestions_without_metrics": sum(1 for d in out if not d["metrics"] and d["origin"] != "google_trends_rss"),
              "trends_rss_candidates": sum(1 for d in out if d["origin"] == "google_trends_rss"), "low_relevance_ideas_dropped": dropped, "seeds": len(seeds)}
    run_doc = {"_id": run_id, "research_id": report["_id"], "trend_id": report["trend_id"], "geo": geo, "language": language, "started_at": now, "finished_at": utcnow(),
               "providers": providers, "seeds": seeds, "counts": counts, "recommendation_basis": basis if primary else None}
    await db[KEYWORD_RUNS].insert_one(run_doc)
    return {"run_id": run_id, "research_id": report["_id"], "geo": geo, "language": language, "research_date": now.isoformat(), "providers": providers, "counts": counts,
            "recommendation_basis": basis if primary else None, "primary": primary["keyword"] if primary else None, "seeds": seeds}
