"""Acquire an article (SSRF-safe fetch -> extraction -> record) and persist it.
Persisted: metadata + a short excerpt + hashes (copyright-conscious). The full text lives only in memory for the current analysis."""
import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from app.core.config import get_settings
from app.core.database import NEWS_ARTICLES, utcnow
from app.modules.news import extract as ex
from app.modules.news import reliability
from app.modules.news.domains import registrable_domain
from app.modules.news.safe_fetch import FetchError, fetch_page, parse_and_check_url
from app.modules.news.textsim import normalize_for_match, simhash64

_TRACKING = re.compile(r"^(utm_|fbclid|gclid|mc_|ref$|ref_|cmpid|ocid|igshid|spm)", re.I)
STATUS_FOR_CODE = {"blocked_robots": "blocked_robots", "access_denied": "access_denied", "not_found": "not_found",
                   "blocked_ssrf": "blocked_ssrf", "invalid_url": "invalid_url"}


@dataclass
class Article:
    rec: Dict[str, Any]
    text: str = ""                                   # in-memory only, never persisted
    extracted: Optional[ex.Extracted] = None
    flags: Dict[str, Any] = field(default_factory=dict)

    @property
    def id(self) -> str:
        return self.rec["_id"]

    @property
    def usable_for_ai(self) -> bool:
        r = self.rec
        return bool(self.text) and r["fetch_status"] == "ok" and not r.get("paywalled") and not r.get("ai_restricted") \
            and not r.get("injection_suspected") and r.get("word_count", 0) >= 40


def normalize_url(url: str) -> str:
    u = urlsplit(url.strip())
    q = [(k, v) for k, v in parse_qsl(u.query, keep_blank_values=True) if not _TRACKING.match(k)]
    return urlunsplit((u.scheme.lower(), (u.hostname or "").lower() + (f":{u.port}" if u.port else ""), u.path or "/", urlencode(q), ""))


def article_id(url: str) -> str:
    return hashlib.sha1(normalize_url(url).encode()).hexdigest()[:24]


def _base_record(url: str, hint_title: Optional[str], hint_source: Optional[str], via: str) -> Dict[str, Any]:
    try:
        host = parse_and_check_url(url)[1]
    except FetchError:
        host = (urlsplit(url).hostname or "")[:253].lower()
    return {"_id": article_id(url), "url": url, "final_url": None, "canonical_url": None, "domain": host,
            "registrable_domain": registrable_domain(host), "publisher": hint_source, "title": hint_title, "description": None,
            "authors": [], "published_at": None, "language": None, "excerpt": None, "word_count": 0, "content_hash": None,
            "simhash": None, "fetch_status": "failed", "fetch_error": None, "fetched_at": utcnow(), "extraction_method": "none",
            "paywalled": False, "paywall_reason": None, "ai_restricted": False, "injection_suspected": False,
            "wire_attribution": None, "discovered_via": via,
            # where the title/publisher came from when the page itself could not be read: never presented as page content
            "metadata_source": "trend_feed" if (hint_title or hint_source) else None}


async def acquire(url: str, *, hint_title: Optional[str] = None, hint_source: Optional[str] = None, via: str = "trend") -> Article:
    rec = _base_record(url, hint_title, hint_source, via)
    try:
        res = await fetch_page(url)
    except FetchError as e:
        rec["fetch_status"] = STATUS_FOR_CODE.get(e.code, "failed")
        rec["fetch_error"] = e.code if e.code != "http_error" else (str(e) or e.code)
        rec["reliability"] = reliability.assess(rec)
        return Article(rec)
    e_ = ex.extract(res.body, url, res.final_url, res.headers)
    rec.update(final_url=res.final_url, canonical_url=e_.canonical_url, domain=(urlsplit(res.final_url).hostname or rec["domain"]).lower(),
               title=e_.title or rec["title"], description=e_.description, publisher=e_.publisher or rec["publisher"], authors=e_.authors,
               published_at=e_.published_at, language=e_.language, word_count=e_.word_count, extraction_method=e_.extraction_method,
               paywalled=e_.paywalled, paywall_reason=e_.paywall_reason, ai_restricted=e_.ai_restricted,
               injection_suspected=e_.injection_suspected, wire_attribution=e_.wire_attribution,
               metadata_source=None if (e_.title or e_.publisher) else rec["metadata_source"])
    rec["registrable_domain"] = registrable_domain(rec["domain"])
    if e_.paywalled:
        rec["fetch_status"] = "paywalled"
    elif not e_.text:
        rec["fetch_status"], rec["fetch_error"] = "failed", "no_article_text_found"
    else:
        rec["fetch_status"] = "ok"
        rec["excerpt"] = ex.excerpt(e_.text)
        norm = normalize_for_match(e_.text)
        rec["content_hash"] = hashlib.sha256(norm.encode()).hexdigest()
        rec["simhash"] = format(simhash64(e_.text), "016x")
    rec["reliability"] = reliability.assess(rec)
    art = Article(rec, e_.text if rec["fetch_status"] == "ok" else "", e_)
    return art


async def persist(db, art: Article, trend_id: Optional[str] = None) -> None:
    rec = {k: v for k, v in art.rec.items() if k != "_id"}
    update: Dict[str, Any] = {"$set": {**rec, "updated_at": utcnow()}, "$setOnInsert": {"created_at": utcnow()}}
    if trend_id:
        update["$addToSet"] = {"trend_ids": trend_id}
    await db[NEWS_ARTICLES].update_one({"_id": art.id}, update, upsert=True)


def public(rec: Dict[str, Any]) -> Dict[str, Any]:
    """API view of an article record."""
    def iso(v: Any) -> Any:
        return v.isoformat() if isinstance(v, datetime) else v
    out = {("id" if k == "_id" else k): iso(v) for k, v in rec.items() if k != "simhash"}
    out["copyright_note"] = "Only metadata and a short excerpt are stored. Follow the link for the full article."
    return out
