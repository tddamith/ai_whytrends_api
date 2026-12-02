"""Transparent source-reliability signals. This is NOT a fact-check of a publisher and not a truth score: it summarises
observable transparency signals plus editor-assigned domain priors (settings.trusted_domains). Every point is listed."""
from typing import Any, Dict

from app.core.config import get_settings
from app.modules.news.domains import registrable_domain

BASIS = "Transparency signals + editor-assigned domain priors. Not a fact-check of the publisher; review before relying on it."


def assess(a: Dict[str, Any]) -> Dict[str, Any]:
    """`a` = article record (url, domain, authors, published_at, publisher, paywalled, injection_suspected, wire_attribution, fetch_status)."""
    signals, score = [], 40
    prior = get_settings().trusted_domains.get(registrable_domain(a.get("domain") or a.get("url") or ""))

    def add(points: int, text: str) -> None:
        nonlocal score
        score += points
        signals.append({"points": points, "signal": text})
    if prior:
        add(25, f"editor-assigned prior: {prior.replace('_', ' ')}")
    if (a.get("url") or "").startswith("https://"):
        add(3, "served over HTTPS")
    if a.get("authors"):
        add(8, "named author")
    else:
        add(-4, "no named author")
    if a.get("published_at"):
        add(8, "publication date present")
    else:
        add(-8, "no publication date")
    if a.get("publisher"):
        add(4, "publisher identified in page metadata")
    if a.get("wire_attribution"):
        add(5, f"attributes a wire service ({a['wire_attribution']})")
    if a.get("paywalled"):
        add(-10, "paywalled: content not verifiable")
    if a.get("injection_suspected"):
        add(-30, "contains text that looks like instructions to an AI (excluded from analysis)")
    if a.get("fetch_status") not in ("ok", None):
        add(-15, f"content not retrieved ({a['fetch_status']})")
    score = max(0, min(100, score))
    return {"score": score, "tier": "high" if score >= 70 else "medium" if score >= 45 else "low", "signals": signals,
            "editor_prior": prior, "basis": BASIS}
