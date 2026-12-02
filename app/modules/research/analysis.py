"""Turn raw model output into a verified report. The model is NOT trusted:
  * a fact counts only through citations whose quote really occurs in the cited source's text
  * 'verified' = grounded in >= 2 INDEPENDENT sources (distinct publishers; syndicated copies collapse into their origin)
  * ungrounded facts, entities and locations are dropped (and counted), never shown
"""
import re
from typing import Any, Dict, List, Optional, Set

from app.modules.news.textsim import normalize_for_match

MAX_SUMMARY = 1500


class AnalysisError(Exception):
    pass


class Sources:
    """Maps the S1..Sn ids the model saw to articles, publisher-independence groups and normalised text."""
    def __init__(self, items: Dict[str, Dict[str, Any]]):
        self.items = items
        self._norm = {k: normalize_for_match(v["text"]) for k, v in items.items()}

    def has_text(self, sid: str, needle: str) -> bool:
        n = normalize_for_match(needle)
        return sid in self._norm and len(n) >= 3 and n in self._norm[sid]

    def quote_ok(self, sid: str, quote: str) -> bool:
        n = normalize_for_match(quote)
        return sid in self._norm and len(n) >= 12 and n in self._norm[sid]

    def ref(self, sid: str, quote: str) -> Dict[str, Any]:
        it = self.items[sid]
        return {"source_id": sid, "article_id": it["article_id"], "publisher": it.get("publisher"), "url": it["url"],
                "published_at": it.get("published_at"), "quote": quote.strip()}


def _evidence(src: Sources, ev: Any) -> List[Dict[str, Any]]:
    out, seen = [], set()
    for e in ev if isinstance(ev, list) else []:
        if isinstance(e, dict) and isinstance(e.get("source_id"), str) and isinstance(e.get("quote"), str) and src.quote_ok(e["source_id"], e["quote"]):
            key = (e["source_id"], normalize_for_match(e["quote"]))
            if key not in seen:
                seen.add(key)
                out.append(src.ref(e["source_id"], e["quote"]))
    return out


def _groups(src: Sources, refs: List[Dict[str, Any]]) -> Set[str]:
    return {src.items[r["source_id"]]["group"] for r in refs}


def _entities(src: Sources, raw: Any) -> List[Dict[str, Any]]:
    out, seen = [], set()
    for e in raw if isinstance(raw, list) else []:
        name = (e.get("name") or "").strip() if isinstance(e, dict) else ""
        if not 2 <= len(name) <= 120 or name.casefold() in seen:
            continue
        cited = [s for s in (e.get("source_ids") or []) if isinstance(s, str) and s in src.items] or list(src.items)
        found = [s for s in cited if src.has_text(s, name)]
        if found:                                   # the name must literally occur in a source: no hallucinated entities
            seen.add(name.casefold())
            out.append({"name": name, "source_ids": found, "article_ids": [src.items[s]["article_id"] for s in found]})
    return out[:15]


def validate(raw: Dict[str, Any], src: Sources, categories: List[str]) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        raise AnalysisError("model output is not an object")
    dropped = {"facts": 0, "conflicts": 0, "entities": 0}

    verified, single = [], []
    for f in raw.get("facts") or []:
        stmt = (f.get("statement") or "").strip() if isinstance(f, dict) else ""
        if not 8 <= len(stmt) <= 500:
            continue
        refs = _evidence(src, f.get("evidence"))
        if not refs:
            dropped["facts"] += 1                   # no verifiable quote => not reported
            continue
        indep = len(_groups(src, refs))
        (verified if indep >= 2 else single).append({"statement": stmt, "independent_sources": indep, "sources": refs})

    conflicts = []
    for c in raw.get("conflicts") or []:
        if not isinstance(c, dict):
            continue
        positions = []
        for p in c.get("positions") or []:
            stmt = (p.get("statement") or "").strip() if isinstance(p, dict) else ""
            refs = _evidence(src, p.get("evidence")) if stmt else []
            if refs:
                positions.append({"statement": stmt[:400], "sources": refs})
        distinct = {normalize_for_match(p["statement"]) for p in positions}
        if len(positions) >= 2 and len(distinct) >= 2 and (c.get("topic") or "").strip():
            conflicts.append({"topic": c["topic"].strip()[:200], "positions": positions})
        else:
            dropped["conflicts"] += 1

    loc = raw.get("event_location") if isinstance(raw.get("event_location"), dict) else {}
    name = (loc.get("name") or "").strip() or None
    country = (loc.get("country") or "").strip() or None
    refs = _evidence(src, loc.get("evidence")) if name else []
    grounded = bool(name) and bool(refs) and any(src.has_text(r["source_id"], name) for r in refs)
    if name and grounded:
        detail = {"name": name, "country": country, "status": "grounded", "evidence": refs}
        text: Optional[str] = name if not country or country.casefold() in name.casefold() else f"{name}, {country}"
    else:
        detail = {"name": None, "country": None, "status": "unverified" if name else "unknown", "evidence": []}
        text = None

    ents = {}
    for k in ("people", "organizations", "locations", "events"):
        got = _entities(src, (raw.get("entities") or {}).get(k))
        dropped["entities"] += max(0, len((raw.get("entities") or {}).get(k) or []) - len(got))
        ents[k] = got

    summary = re.sub(r"\s+", " ", (raw.get("summary") or "")).strip()
    if len(summary) > MAX_SUMMARY:
        summary = summary[:MAX_SUMMARY].rsplit(" ", 1)[0] + " …"
    category = raw.get("category") if raw.get("category") in categories else "Other"
    event = re.sub(r"\s+", " ", (raw.get("event") or "")).strip()[:200] or None
    return {"event": event, "category": category, "event_location": text, "event_location_detail": detail, "entities": ents,
            "verified_facts": verified, "single_source_facts": single, "conflicting_facts": conflicts,
            "summary": summary or None, "dropped_ungrounded": dropped}
