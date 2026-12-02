"""Research pipeline: gather -> group/dedupe -> reliability -> sensitivity -> AI analysis -> verification -> status."""
import logging
import secrets
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from app.core.config import get_settings
from app.core.database import RESEARCH_REPORTS, TOPICS, utcnow
from app.core.redis import acquire_lock, release_lock
from app.modules.news import discovery, sensitivity
from app.modules.news.service import Article, persist
from app.modules.research import analysis, llm as llmmod

log = logging.getLogger(__name__)
MAX_LLM_SOURCES = 8
EMPTY_CONTENT: Dict[str, Any] = {
    "event": None, "category": None, "event_location": None,
    "event_location_detail": {"name": None, "country": None, "status": "unknown", "evidence": []},
    "entities": {"people": [], "organizations": [], "locations": [], "events": []},
    "verified_facts": [], "single_source_facts": [], "conflicting_facts": [], "summary": None,
    "dropped_ungrounded": {"facts": 0, "conflicts": 0, "entities": 0},
}
DISCLAIMER = ("AI-assisted research summary. Facts are listed only when a supporting quote was found verbatim in the cited source; "
              "check the sources before publishing. Source reliability is a heuristic, not a fact-check.")


def new_id() -> str:
    return secrets.token_hex(12)


async def create_report(db, trend: Dict[str, Any], attempt: int = 1, report_id: Optional[str] = None) -> str:
    rid, now = report_id or new_id(), utcnow()
    doc = {"_id": rid, "trend_id": trend["_id"], "topic": trend["keyword"], "trend_country": trend["country"],
           "approx_traffic": trend.get("approx_traffic"), "status": "queued", "attempt": attempt, "steps": [], "warnings": [],
           "sources": [], "created_at": now, "updated_at": now, "started_at": None, "finished_at": None, "error": None,
           "requires_review": False, "review_reasons": [], "review": None}
    if report_id:
        await db[RESEARCH_REPORTS].replace_one({"_id": rid}, {**doc, "created_at": (await db[RESEARCH_REPORTS].find_one({"_id": rid}))["created_at"]})
    else:
        await db[RESEARCH_REPORTS].insert_one(doc)
    return rid


async def is_running(db, trend_id: str, minutes: int = 15) -> Optional[str]:
    since = utcnow() - timedelta(minutes=minutes)
    d = await db[RESEARCH_REPORTS].find_one({"trend_id": trend_id, "status": {"$in": ["queued", "running"]}, "updated_at": {"$gte": since}})
    return d["_id"] if d else None


async def run_pipeline(db, report_id: str, use_gdelt: bool = True) -> None:
    rep = await db[RESEARCH_REPORTS].find_one({"_id": report_id})
    if not rep:
        return
    token = await acquire_lock(f"research:{rep['trend_id']}", 900)
    if token is None:
        await _finish(db, report_id, "failed", error="Another research run for this trend is already active.")
        return
    try:
        await _run(db, rep, use_gdelt)
    except Exception:  # noqa: BLE001
        log.exception("research pipeline crashed for %s", report_id)
        await _finish(db, report_id, "failed", error="Internal error while researching this trend. See server logs.")
    finally:
        await release_lock(f"research:{rep['trend_id']}", token)


async def _finish(db, rid: str, default_status: str, /, **fields: Any) -> None:
    fields["status"] = fields.get("status", default_status)      # done_fields() may refine the status (e.g. completed -> needs_review)
    await db[RESEARCH_REPORTS].update_one({"_id": rid}, {"$set": {"finished_at": utcnow(), "updated_at": utcnow(), **fields}})


def _source_rows(g: discovery.Gathered, used: Dict[str, str]) -> List[Dict[str, Any]]:
    rows = []
    for a in g.articles:
        r, i = a.rec, g.info[a.id]
        reason = None
        if a.id not in used:
            # most security-relevant reason first, so an injected page is never explained away as "just a copy"
            reason = ("text looks like instructions to an AI (excluded)" if r.get("injection_suspected")
                      else "publisher asked that AI not use this content" if r.get("ai_restricted")
                      else "paywalled" if r.get("paywalled")
                      else "blocked by robots.txt" if r["fetch_status"] == "blocked_robots"
                      else f"not readable ({r['fetch_status']})" if r["fetch_status"] != "ok"
                      else "syndicated copy of another source" if i["syndication_of"]
                      else "not about the same story" if not i["in_story"]
                      else "limit on sources sent to the AI")
        rows.append({"article_id": a.id, "source_id": used.get(a.id), "url": r["url"], "title": r.get("title"), "publisher": r.get("publisher"),
                     "domain": r.get("domain"), "published_at": r.get("published_at"), "fetch_status": r["fetch_status"],
                     "discovered_via": r.get("discovered_via"), "in_story": i["in_story"], "similarity": i["similarity"],
                     "syndication_of": i["syndication_of"], "duplicate_kind": i["duplicate_kind"],
                     "reliability": {k: r["reliability"][k] for k in ("score", "tier")}, "used_for_analysis": a.id in used, "excluded_reason": reason})
    return rows


async def _run(db, rep: Dict[str, Any], use_gdelt: bool) -> None:
    s, rid = get_settings(), rep["_id"]
    await db[RESEARCH_REPORTS].update_one({"_id": rid}, {"$set": {"status": "running", "started_at": utcnow(), "updated_at": utcnow()}})
    trend = await db[TOPICS].find_one({"_id": rep["trend_id"]})
    if not trend:
        await _finish(db, rid, "failed", error="The trend no longer exists.")
        return
    steps: List[dict] = []

    g = await discovery.gather(trend["keyword"], trend.get("news", []), use_gdelt, steps)
    for a in g.articles:
        await persist(db, a, trend["_id"])

    # ---- choose what the AI may read: readable, permitted, in-story origins (copies are collapsed into their origin)
    cands = [a for a in g.articles if a.usable_for_ai and g.info[a.id]["in_story"] and not g.info[a.id]["syndication_of"]]
    cands.sort(key=lambda a: (-a.rec["reliability"]["score"], a.rec["published_at"].timestamp() if a.rec.get("published_at") else float("inf")))
    chosen = cands[:MAX_LLM_SOURCES]
    sid_of = {a.id: f"S{i + 1}" for i, a in enumerate(chosen)}
    rows = _source_rows(g, sid_of)
    in_story = [a for a in g.articles if g.info[a.id]["in_story"]]
    copies = sum(1 for a in in_story if g.info[a.id]["syndication_of"])
    base = {"sources": rows, "sources_count": len(in_story) - copies, "syndicated_copies": copies,
            "independent_sources_count": len({a.rec["registrable_domain"] for a in chosen}), "steps": steps, "gdelt_status": g.gdelt_status,
            "model": None, "prompt_version": llmmod.PROMPT_VERSION}

    texts = [rep["topic"]] + [x for a in in_story for x in (a.rec.get("title"), a.rec.get("description"), a.rec.get("excerpt"))]
    reasons = sensitivity.assess(texts)
    if any(a.rec.get("injection_suspected") for a in g.articles):
        reasons = reasons + ["source_contains_instruction_like_text"]

    def done_fields(content: Dict[str, Any], status: str, warnings: List[str], error: Optional[str] = None) -> Dict[str, Any]:
        rv = list(reasons)
        if content.get("category") in ("Crime", "Disaster", "Health"):
            rv.append(f"category_{content['category'].lower()}")
        rv = list(dict.fromkeys(rv))
        # sensitive / high-impact content is never auto-completed: a person must review it first
        final = "needs_review" if (rv and status == "completed") else status
        return {**EMPTY_CONTENT, **base, **content, "warnings": warnings, "error": error, "requires_review": bool(rv), "review_reasons": rv,
                "review": {"status": "pending"} if rv else None, "status": final}

    if not chosen:
        why = "No readable article text was available (paywalled, blocked by robots.txt, restricted, or unreachable)."
        steps.append({"step": "select_sources", "status": "error", "detail": why, "at": utcnow().isoformat()})
        await _finish(db, rid, "failed", **done_fields({}, "failed", [], why))
        return
    steps.append({"step": "select_sources", "status": "ok", "detail": f"{len(chosen)} sources sent for analysis", "at": utcnow().isoformat()})

    model = llmmod.get_llm()
    if model is None:
        steps.append({"step": "ai_analysis", "status": "skipped", "detail": "OPENAI_API_KEY not configured", "at": utcnow().isoformat()})
        await _finish(db, rid, "partial", **done_fields({}, "partial", ["ai_unavailable: set OPENAI_API_KEY and retry to get the AI summary"]))
        return

    maxc = s.research_max_chars_per_source
    items = {sid_of[a.id]: {"article_id": a.id, "url": a.rec["url"], "publisher": a.rec.get("publisher"), "title": a.rec.get("title"),
                            "published_at": a.rec["published_at"].isoformat() if a.rec.get("published_at") else None,
                            "group": a.rec["registrable_domain"], "text": a.text[:maxc]} for a in chosen}
    try:
        raw = await model.analyze(rep["topic"], rep["trend_country"], [{"id": k, **v} for k, v in items.items()])
        content = analysis.validate(raw, analysis.Sources(items), llmmod.CATEGORIES)
    except (llmmod.AIError, analysis.AnalysisError) as e:
        steps.append({"step": "ai_analysis", "status": "error", "detail": str(e)[:200], "at": utcnow().isoformat()})
        await _finish(db, rid, "partial", **done_fields({}, "partial", [f"ai_error: {str(e)[:200]}"], None))
        return
    dropped = content["dropped_ungrounded"]
    steps.append({"step": "ai_analysis", "status": "ok", "at": utcnow().isoformat(),
                  "detail": f"{len(content['verified_facts'])} verified, {len(content['single_source_facts'])} single-source, {len(content['conflicting_facts'])} conflicts; "
                            f"dropped {dropped['facts']} ungrounded facts"})
    warnings = []
    if base["independent_sources_count"] < 2:
        warnings.append("single_independent_source: nothing could be cross-verified")
    base["model"] = getattr(model, "model", None)
    await _finish(db, rid, "completed", **done_fields(content, "completed", warnings))


def public(d: Dict[str, Any]) -> Dict[str, Any]:
    def conv(v: Any) -> Any:
        if isinstance(v, datetime):
            return v.isoformat()
        if isinstance(v, dict):
            return {k: conv(x) for k, x in v.items()}
        if isinstance(v, list):
            return [conv(x) for x in v]
        return v
    out = conv({("id" if k == "_id" else k): v for k, v in d.items()})
    out["research_status"] = out.get("status")
    out["ai_generated"] = bool(out.get("summary"))
    out["disclaimer"] = DISCLAIMER
    return out
