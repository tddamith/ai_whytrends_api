import csv
import io
import math
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from fastapi.responses import Response

from app.core.database import KEYWORD_RUNS, KEYWORD_SNAPSHOTS, KEYWORDS, RESEARCH_REPORTS, get_db, utcnow
from app.modules.auth.dependencies import rate_limited_scope
from app.modules.auth.schemas import Principal
from app.modules.keywords import ads_client, scoring, service
from app.modules.keywords.schemas import ResearchRequest, SelectionRequest

router = APIRouter(prefix="/api/v1/keywords", tags=["keywords"])
read, research_scope, select_scope = rate_limited_scope("keywords:read"), rate_limited_scope("keywords:research"), rate_limited_scope("keywords:select")
HEX = r"^[a-f0-9]{24}$"
GOOGLE_NOTE = ("Search volume and competition come only from Google Ads Keyword Planner when a value is shown. Competition is Google Ads advertiser competition, "
               "not organic/content difficulty. Suggestions without metrics are generated from the verified story and have no search data.")
SORTS = {"opportunity_score": "opportunity_score", "avg_monthly_searches": "metrics.avg_monthly_searches", "relevance": "relevance", "keyword": "keyword", "research_date": "research_date"}


def out(d: Dict[str, Any]) -> Dict[str, Any]:
    m = d.get("metrics")
    return {"id": d["_id"], "keyword": d["keyword"], "research_id": d["research_id"], "trend_id": d.get("trend_id"), "geo": d["geo"], "language": d["language"],
            "origin": d["origin"], "ai_generated": d.get("ai_generated", False), "google_metrics": bool(m), "metrics_source": d.get("metrics_source"),
            "metrics": ({k: v for k, v in m.items() if k != "monthly_search_volumes"} if m else None), "has_history": bool(m and m.get("monthly_search_volumes")),
            "monthly_search_volumes": (m or {}).get("monthly_search_volumes", []),
            "trend_signal": d.get("trend_signal"), "intent": d["intent"], "intent_rule": d["intent_rule"], "classification": d["classification"], "recommended": d["recommended"],
            "recommendation_basis": d.get("recommendation_basis"), "selection": d.get("selection"), "relevance": d["relevance"], "opportunity_score": d.get("opportunity_score"),
            "score_breakdown": d.get("score_breakdown"), "country_signal": d.get("country_signal"), "seed_why": d.get("seed_why"),
            "research_date": d["research_date"].isoformat() if d.get("research_date") else None}


def build_query(research_id=None, trend_id=None, geo=None, language=None, intent=None, classification=None, kind=None, q=None, min_volume=None, min_relevance=None,
                selection=None, recommended=None) -> Dict[str, Any]:
    f: Dict[str, Any] = {}
    for k, v in (("research_id", research_id), ("trend_id", trend_id), ("geo", geo.upper() if geo else None), ("language", language), ("intent", intent),
                 ("classification", classification), ("selection", selection)):
        if v:
            f[k] = v
    if recommended is not None:
        f["recommended"] = recommended
    if kind == "google":
        f["metrics"] = {"$ne": None}
    elif kind == "generated":
        f["metrics"] = None
        f["origin"] = {"$ne": "google_trends_rss"}
    elif kind == "trends_rss":
        f["origin"] = "google_trends_rss"
    if q:
        import re
        f["normalized"] = {"$regex": re.escape(q.casefold())}
    if min_volume is not None:
        f["metrics.avg_monthly_searches"] = {"$gte": min_volume}
    if min_relevance is not None:
        f["relevance"] = {"$gte": min_relevance}
    return f


FILTERS = dict(research_id=Query(None, pattern=HEX), trend_id=Query(None, pattern=HEX), geo=Query(None, pattern=r"^[A-Za-z]{2}$"), language=Query(None, pattern=r"^[a-z]{2}$"),
               intent=Query(None, pattern="^(informational|navigational|commercial)$"), classification=Query(None, pattern="^(primary|secondary|long_tail|question|other)$"),
               kind=Query(None, pattern="^(google|generated|trends_rss)$"), q=Query(None, max_length=100), min_volume=Query(None, ge=0), min_relevance=Query(None, ge=0, le=100),
               selection=Query(None, pattern="^(primary|secondary)$"), recommended=Query(None))


@router.post("/research")
async def research(body: ResearchRequest, who: Principal = Depends(research_scope), db=Depends(get_db)):
    """Run keyword research for a COMPLETED research report. Synchronous (one Google Ads call, bounded by a timeout)."""
    rep = await db[RESEARCH_REPORTS].find_one({"_id": body.research_id})
    if not rep:
        raise HTTPException(404, "Research report not found")
    if rep["status"] != "completed":
        raise HTTPException(409, f"Keyword research needs a completed report (this one is {rep['status']}). "
                                 + ("Sensitive stories must be approved by an editor first." if rep["status"] == "needs_review" else ""))
    geo = (body.geo or rep["trend_country"]).upper()
    if geo not in ads_client.GEO_TARGETS:
        raise HTTPException(422, f"Country {geo} is not supported. Supported: {', '.join(sorted(ads_client.GEO_TARGETS))}")
    language = body.language or ads_client.DEFAULT_LANGUAGE.get(geo, "en")
    lid = body.language_id or (ads_client.LANGUAGES.get(language) or (None, None))[1]
    if lid is None:
        raise HTTPException(422, f"Language '{language}' is not in the built-in table; pass language_id (a Google Ads languageConstants id).")
    return await service.run(db, rep, geo=geo, language=language, language_id=lid, include_rss_fallback=body.include_rss_fallback, extra_seeds=body.extra_seeds)


@router.get("")
async def list_keywords(sort: str = Query("opportunity_score", pattern="^(opportunity_score|avg_monthly_searches|relevance|keyword|research_date)$"),
                        order: str = Query("desc", pattern="^(asc|desc)$"), page: int = Query(1, ge=1, le=10000), page_size: int = Query(50, ge=1, le=200),
                        _: Principal = Depends(read), db=Depends(get_db), research_id: Optional[str] = FILTERS["research_id"], trend_id: Optional[str] = FILTERS["trend_id"],
                        geo: Optional[str] = FILTERS["geo"], language: Optional[str] = FILTERS["language"], intent: Optional[str] = FILTERS["intent"],
                        classification: Optional[str] = FILTERS["classification"], kind: Optional[str] = FILTERS["kind"], q: Optional[str] = FILTERS["q"],
                        min_volume: Optional[int] = FILTERS["min_volume"], min_relevance: Optional[int] = FILTERS["min_relevance"],
                        selection: Optional[str] = FILTERS["selection"], recommended: Optional[bool] = FILTERS["recommended"]):
    f = build_query(research_id, trend_id, geo, language, intent, classification, kind, q, min_volume, min_relevance, selection, recommended)
    total = await db[KEYWORDS].count_documents(f)
    cur = db[KEYWORDS].find(f).sort([(SORTS[sort], -1 if order == "desc" else 1), ("_id", 1)]).skip((page - 1) * page_size).limit(page_size)
    return {"items": [out(d) for d in await cur.to_list(length=page_size)], "total": total, "page": page, "page_size": page_size, "pages": max(1, math.ceil(total / page_size)), "note": GOOGLE_NOTE}


@router.get("/opportunities")
async def opportunities(research_id: str = Query(None, pattern=HEX), geo: Optional[str] = Query(None, pattern=r"^[A-Za-z]{2}$"), limit: int = Query(10, ge=1, le=50),
                        _: Principal = Depends(read), db=Depends(get_db)):
    """Best keyword opportunities. Ranked by opportunity score when Google metrics exist; otherwise by relevance, clearly marked as metric-free."""
    base = build_query(research_id=research_id, geo=geo, min_relevance=scoring.MIN_RECOMMEND_RELEVANCE)
    with_m = await db[KEYWORDS].find({**base, "opportunity_score": {"$ne": None}}).sort([("opportunity_score", -1), ("_id", 1)]).limit(limit).to_list(length=limit)
    if with_m:
        return {"metrics_available": True, "ranked_by": "opportunity_score", "items": [out(d) for d in with_m], "note": GOOGLE_NOTE}
    fallback = await db[KEYWORDS].find({**base, "classification": {"$ne": "question"}}).sort([("relevance", -1), ("_id", 1)]).limit(limit).to_list(length=limit)
    return {"metrics_available": False, "ranked_by": "relevance", "items": [out(d) for d in fallback],
            "note": "No Google search metrics are available for this research, so these are ranked by relevance to the verified story only. " + GOOGLE_NOTE}


def _safe_cell(v: Any) -> Any:
    """Keywords come from untrusted article text: neutralise spreadsheet formula injection (=, +, -, @, tab, CR)."""
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + v
    return v


@router.get("/export")
async def export_csv(_: Principal = Depends(read), db=Depends(get_db), research_id: Optional[str] = FILTERS["research_id"], geo: Optional[str] = FILTERS["geo"],
                     language: Optional[str] = FILTERS["language"], intent: Optional[str] = FILTERS["intent"], classification: Optional[str] = FILTERS["classification"],
                     kind: Optional[str] = FILTERS["kind"], q: Optional[str] = FILTERS["q"], selection: Optional[str] = FILTERS["selection"]):
    f = build_query(research_id=research_id, geo=geo, language=language, intent=intent, classification=classification, kind=kind, q=q, selection=selection)
    docs = await db[KEYWORDS].find(f).sort([("opportunity_score", -1), ("relevance", -1), ("_id", 1)]).limit(5000).to_list(length=5000)
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(["keyword", "data_source", "avg_monthly_searches", "ad_competition", "ad_competition_index", "country", "language", "intent", "classification", "recommended",
                "selected_as", "relevance", "opportunity_score", "research_date", "research_id"])
    for d in docs:
        o, m = out(d), d.get("metrics") or {}
        src = "Google Ads Keyword Planner" if m else ("Google Trends RSS (no volume)" if d["origin"] == "google_trends_rss" else "Generated suggestion (no volume)")
        w.writerow([_safe_cell(x) for x in [o["keyword"], src, m.get("avg_monthly_searches"), m.get("competition"), m.get("competition_index"), o["geo"], o["language"], o["intent"],
                                             o["classification"], "yes" if o["recommended"] else "no", o["selection"] or "", o["relevance"], o["opportunity_score"], o["research_date"], o["research_id"]]])
    name = f"keywords-{research_id or 'all'}.csv"
    return Response(content=buf.getvalue(), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})


@router.get("/history/{kid}")
async def history(kid: str = Path(..., pattern=HEX), _: Principal = Depends(read), db=Depends(get_db)):
    """Monthly search history as reported by Google (last 12 months before the research date) plus our saved snapshots over time."""
    d = await db[KEYWORDS].find_one({"_id": kid})
    if not d:
        raise HTTPException(404, "Keyword not found")
    m = d.get("metrics")
    snaps = await db[KEYWORD_SNAPSHOTS].find({"keyword_id": kid}).sort("day", 1).to_list(length=1000)
    return {"id": kid, "keyword": d["keyword"], "geo": d["geo"], "language": d["language"], "available": bool(m and m.get("monthly_search_volumes")),
            "monthly_search_volumes": (m or {}).get("monthly_search_volumes", []), "snapshots": [{"day": s["day"], "avg_monthly_searches": s.get("avg_monthly_searches"),
            "competition": s.get("competition"), "competition_index": s.get("competition_index")} for s in snaps],
            "research_date": d["research_date"].isoformat() if d.get("research_date") else None,
            "note": "Monthly volumes are the figures Google Keyword Planner returned at the research date. No values are estimated." if m else
                    "No Google metrics exist for this keyword, so there is no search history."}


@router.get("/{kid}")
async def get_keyword(kid: str = Path(..., pattern=HEX), _: Principal = Depends(read), db=Depends(get_db)):
    d = await db[KEYWORDS].find_one({"_id": kid})
    if not d:
        raise HTTPException(404, "Keyword not found")
    return {**out(d), "note": GOOGLE_NOTE}


@router.post("/{kid}/selection")
async def select(body: SelectionRequest, kid: str = Path(..., pattern=HEX), who: Principal = Depends(select_scope), db=Depends(get_db)):
    """Choose the primary (exactly one per research+country+language) or secondary keywords. A person's choice is stored separately from the recommendation."""
    d = await db[KEYWORDS].find_one({"_id": kid})
    if not d:
        raise HTTPException(404, "Keyword not found")
    if d.get("classification") == "question" and body.role == "primary":
        raise HTTPException(422, "A question cannot be the primary keyword; choose it as secondary.")
    scope = {"research_id": d["research_id"], "geo": d["geo"], "language": d["language"]}
    role = None if body.role == "none" else body.role
    if role == "primary":
        await db[KEYWORDS].update_many({**scope, "selection": "primary"}, {"$set": {"selection": None}})
    await db[KEYWORDS].update_one({"_id": kid}, {"$set": {"selection": role, "selected_by": who.name, "selected_at": utcnow()}})
    return out(await db[KEYWORDS].find_one({"_id": kid}))
