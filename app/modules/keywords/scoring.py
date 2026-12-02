"""Relevance and opportunity scoring. Transparent heuristics: every weight is a constant below and the breakdown is stored with the keyword.
An opportunity score exists ONLY when Google returned metrics; otherwise it is None (nothing is estimated)."""
import math
import re
from typing import Any, Dict, List, Optional, Tuple

from app.modules.keywords.seeds import norm
from app.modules.news.textsim import tokens

W_RELEVANCE, W_VOLUME, W_COMPETITION, W_INTENT, W_COUNTRY = 0.40, 0.30, 0.15, 0.10, 0.05
COMPETITION_SCORE = {"LOW": 1.0, "MEDIUM": 0.6, "HIGH": 0.25, None: 0.5}
INTENT_SCORE = {"informational": 1.0, "commercial": 0.7, "navigational": 0.2}
VOLUME_CAP = 100_000          # volumes are log-scaled against this ceiling
MIN_RECOMMEND_RELEVANCE = 30

ISO_ALIASES = {"us": "US", "usa": "US", "u.s.": "US", "united states": "US", "united states of america": "US", "america": "US", "uk": "GB", "u.k.": "GB", "united kingdom": "GB",
               "britain": "GB", "great britain": "GB", "england": "GB", "scotland": "GB", "wales": "GB", "sri lanka": "LK", "india": "IN", "australia": "AU", "canada": "CA",
               "germany": "DE", "japan": "JP", "brazil": "BR", "singapore": "SG", "france": "FR", "pakistan": "PK", "uae": "AE", "united arab emirates": "AE"}


def event_country(report: Dict[str, Any]) -> Optional[str]:
    d = report.get("event_location_detail") or {}
    if d.get("status") != "grounded" or not d.get("country"):
        return None
    return ISO_ALIASES.get(d["country"].strip().casefold())


def country_signal(geo: str, report: Dict[str, Any]) -> str:
    if event_country(report) == geo:
        return "event_country"
    if report.get("trend_country") == geo:
        return "trend_country"
    return "other"


def _toks(text: str) -> List[str]:
    return [w for w in re.findall(r"\w+", text.casefold()) if len(w) > 1 and w not in {"the", "and", "for", "of", "in", "on", "to", "a", "is"}]


def story_phrases(report: Dict[str, Any]) -> List[str]:
    d = report.get("event_location_detail") or {}
    names = [report.get("topic") or "", d.get("name") if d.get("status") == "grounded" else ""]
    for k in ("people", "organizations", "locations"):
        names += [e["name"] for e in (report.get("entities") or {}).get(k, [])]
    return [n for n in (norm(x) for x in names) if len(n) >= 3]


def relevance(kw: str, terms: List[str], phrases: List[str], is_seed: bool) -> Tuple[int, Dict[str, Any]]:
    kt = _toks(kw)
    termset = set(terms) | {w for p in phrases for w in _toks(p)}
    coverage = (sum(1 for w in kt if w in termset or w[:5] in {t[:5] for t in termset if len(t) >= 5}) / len(kt)) if kt else 0.0
    nk = norm(kw)
    phrase_hit = 1.0 if any(p in nk or nk in p for p in phrases) else 0.0
    score = round(100 * (0.5 * coverage + 0.35 * phrase_hit + 0.15 * (1.0 if is_seed else 0.0)))
    return score, {"token_coverage": round(coverage, 2), "story_phrase_match": bool(phrase_hit), "seed": is_seed}


def opportunity(metrics: Optional[Dict[str, Any]], rel: int, intent: str, country: str) -> Tuple[Optional[float], Optional[Dict[str, Any]]]:
    if not metrics or metrics.get("avg_monthly_searches") is None:
        return None, None
    vol = min(1.0, math.log10(1 + max(0, metrics["avg_monthly_searches"])) / math.log10(1 + VOLUME_CAP))
    comp = COMPETITION_SCORE.get(metrics.get("competition"), 0.5)
    ints = INTENT_SCORE.get(intent, 0.5)
    cn = {"event_country": 1.0, "trend_country": 0.6}.get(country, 0.0)
    parts = {"relevance": W_RELEVANCE * rel / 100, "volume": W_VOLUME * vol, "ad_competition": W_COMPETITION * comp, "intent": W_INTENT * ints, "country": W_COUNTRY * cn}
    return round(100 * sum(parts.values()), 1), {k: round(100 * v, 1) for k, v in parts.items()} | {"note": "heuristic; ad_competition is Google Ads advertiser competition, not organic difficulty"}
