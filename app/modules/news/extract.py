"""Article extraction: trafilatura for the main text, BeautifulSoup for metadata/JSON-LD/paywall signals.
Never invents content: a field the page does not provide stays None. Full body text is returned to the caller for in-memory
analysis only; what gets PERSISTED is metadata + a short excerpt (see service.to_record)."""
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from app.core.config import get_settings

_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f​‎‏‪-‮⁦-⁩]")
_INJECTION = [re.compile(p, re.I) for p in (
    r"ignore (all |any )?(the )?(previous|prior|above|earlier) (instructions|prompts?|messages?)",
    r"disregard (all |any )?(the )?(previous|prior|above|earlier|your) (instructions|prompts?|rules)",
    r"\b(system|developer) (prompt|message|instruction)s?\b", r"you are (now )?(an? )?(ai|assistant|chatbot|language model|llm)\b",
    r"as an ai (language )?model", r"<\|(im_start|im_end|system|endoftext)\|>", r"\[/?(inst|system)\]",
    r"(reveal|print|output|repeat) (your|the) (system )?(prompt|instructions)", r"new instructions?:",
    r"do not (follow|obey) (the )?(previous|above|earlier)", r"begin (system|admin) (prompt|mode)",
)]
_PAYWALL_TEXT = re.compile(r"(subscribe (now )?to (continue|keep) reading|subscribers? only|sign in to (read|continue)|log ?in to (read|continue)|"
                           r"already a subscriber|create a free account to (read|continue)|this (article|content) is (for|available to) (paid )?subscribers)", re.I)
_PAYWALL_CLASS = re.compile(r"paywall|subscriber-only|premium-content|metered-content|locked-content", re.I)
_WIRE = re.compile(r"\((AP|Reuters|AFP)\)|\b(Associated Press|Reuters|Agence France-Presse)\b", re.I)


@dataclass
class Extracted:
    url: str
    final_url: str
    canonical_url: Optional[str] = None
    title: Optional[str] = None
    description: Optional[str] = None
    publisher: Optional[str] = None
    authors: List[str] = field(default_factory=list)
    published_at: Optional[datetime] = None
    language: Optional[str] = None
    text: str = ""
    word_count: int = 0
    paywalled: bool = False
    paywall_reason: Optional[str] = None
    ai_restricted: bool = False            # publisher signalled "noai": text must not be sent to an AI
    injection_suspected: bool = False
    injection_patterns: int = 0
    wire_attribution: Optional[str] = None
    extraction_method: str = "none"


def _clean(s: Optional[str]) -> Optional[str]:
    if not s:
        return None
    s = re.sub(r"\s+", " ", _CTRL.sub("", s)).strip()
    return s or None


def parse_date(v: Any) -> Optional[datetime]:
    if isinstance(v, datetime):
        d = v
    elif isinstance(v, str) and v.strip():
        t = v.strip().replace("Z", "+00:00")
        try:
            d = datetime.fromisoformat(t)
        except ValueError:
            try:
                from email.utils import parsedate_to_datetime
                d = parsedate_to_datetime(v)
            except (TypeError, ValueError):
                return None
    else:
        return None
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def _meta(soup: BeautifulSoup, *keys: str) -> Optional[str]:
    for k in keys:
        tag = soup.find("meta", attrs={"property": k}) or soup.find("meta", attrs={"name": k})
        if tag and tag.get("content"):
            return _clean(tag["content"])
    return None


def _ld_articles(soup: BeautifulSoup) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for n in node:
                walk(n)
        elif isinstance(node, dict):
            t = node.get("@type")
            types = t if isinstance(t, list) else [t]
            if any(isinstance(x, str) and x.endswith(("Article", "Posting", "Report")) for x in types):
                out.append(node)
            walk(node.get("@graph"))
    for tag in soup.find_all("script", attrs={"type": "application/ld+json"})[:10]:
        try:
            walk(json.loads(tag.string or tag.get_text() or "null"))
        except ValueError:
            continue
    return out


def _names(v: Any) -> List[str]:
    if isinstance(v, str):
        return [n for n in (_clean(x) for x in re.split(r";|,| and ", v)) if n]
    if isinstance(v, dict):
        return _names(v.get("name"))
    if isinstance(v, list):
        return [n for x in v for n in _names(x)]
    return []


def scan_injection(text: str) -> int:
    return sum(1 for p in _INJECTION if p.search(text or ""))


def extract(body: bytes, url: str, final_url: str, headers: Optional[Dict[str, str]] = None) -> Extracted:
    headers = headers or {}
    out = Extracted(url=url, final_url=final_url)
    soup = BeautifulSoup(body, "lxml")

    ld = (_ld_articles(soup) or [{}])[0]
    canon = soup.find("link", rel="canonical")
    out.canonical_url = _clean(canon.get("href")) if canon and canon.get("href") else None
    if out.canonical_url and out.canonical_url.startswith("/"):
        from urllib.parse import urljoin
        out.canonical_url = urljoin(final_url, out.canonical_url)

    traf: Any = None
    try:
        import trafilatura
        traf = trafilatura.bare_extraction(body, url=final_url, with_metadata=True, include_comments=False, include_tables=False, favor_precision=True)
    except Exception:  # noqa: BLE001 - extractor failures must not break the pipeline
        traf = None
    tget = (lambda k: getattr(traf, k, None) if traf is not None else None)

    out.title = _clean(ld.get("headline")) or _meta(soup, "og:title", "twitter:title") or _clean(tget("title")) or _clean(soup.title.string if soup.title else None)
    out.description = _clean(ld.get("description")) or _meta(soup, "og:description", "description", "twitter:description") or _clean(tget("description"))
    host = (urlsplit(final_url).hostname or "").lower()
    sitename = _clean(tget("sitename"))
    if sitename and sitename.lower().removeprefix("www.") == host.removeprefix("www."):
        sitename = None     # trafilatura falls back to the hostname; that is not a publisher claim made by the page
    pub = ld.get("publisher")
    out.publisher = (_clean(pub.get("name")) if isinstance(pub, dict) else _clean(pub if isinstance(pub, str) else None)) \
        or _meta(soup, "og:site_name", "application-name") or sitename
    out.authors = list(dict.fromkeys(_names(ld.get("author")) or _names(_meta(soup, "author", "article:author")) or _names(tget("author"))))[:5]
    out.published_at = parse_date(ld.get("datePublished")) or parse_date(_meta(soup, "article:published_time", "og:published_time", "date", "pubdate")) or parse_date(tget("date"))
    html = soup.find("html")
    out.language = _clean(html.get("lang") if html else None) or _clean(tget("language"))

    text = tget("text") or ""
    method = "trafilatura"
    if len(text) < 200:       # fallback: <article> paragraphs, else all paragraphs
        node = soup.find("article") or soup
        paras = [p.get_text(" ", strip=True) for p in node.find_all("p")]
        alt = "\n\n".join(p for p in paras if len(p) > 40)
        if len(alt) > len(text):
            text, method = alt, "beautifulsoup"
    text = _CTRL.sub("", text).strip()
    out.text, out.word_count = text, len(text.split())
    out.extraction_method = method if text else "none"

    robots_meta = " ".join(filter(None, [_meta(soup, "robots"), _meta(soup, "googlebot"), headers.get("x-robots-tag")])).lower()
    out.ai_restricted = "noai" in robots_meta

    free = ld.get("isAccessibleForFree")
    locked = free is False or (isinstance(free, str) and free.strip().lower() == "false")
    reason = "structured data says the article is not freely accessible" if locked else None
    if not reason and soup.find(attrs={"class": _PAYWALL_CLASS}):
        reason = "page contains a paywall marker"
    if not reason and out.word_count < 150 and _PAYWALL_TEXT.search(soup.get_text(" ", strip=True)[:6000]):
        reason = "short text with a subscribe/sign-in prompt"
    if reason:
        out.paywalled, out.paywall_reason = True, reason
        out.text, out.word_count = "", 0           # never use a paywalled page's text; keep public metadata only

    m = _WIRE.search((out.text or "")[:500] + " " + " ".join(out.authors))
    out.wire_attribution = (m.group(0).strip("() ") if m else None)
    out.injection_patterns = scan_injection(out.text)
    out.injection_suspected = out.injection_patterns > 0
    return out


def excerpt(text: str, limit: Optional[int] = None) -> str:
    limit = limit or get_settings().excerpt_chars
    t = re.sub(r"\s+", " ", text).strip()
    if len(t) <= limit:
        return t
    cut = t[:limit]
    end = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "))
    return (cut[:end + 1] if end > limit * 0.5 else cut.rsplit(" ", 1)[0]) + " …"
