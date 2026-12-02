"""GDELT DOC 2.0 API (artlist). GDELT returns ARTICLES, not trends, so topics here are DERIVED:
recurring multi-word headline phrases across recent articles from a country's outlets.
They carry `mentions` (article count) and no search-traffic number."""
import asyncio
import json
import re
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import List, Optional

from app.core.config import get_settings
from app.modules.collector.countries import COUNTRIES
from app.modules.collector.http import fetch_bytes
from app.modules.collector.models import CollectorError, RawTopic

API_URL = "https://api.gdeltproject.org/api/v2/doc/doc"
_gate_state = {"loop": None, "lock": None}   # GDELT asks for <= 1 request / 5 s, so calls are serialised and spaced
_last_call = 0.0


def _gate() -> asyncio.Lock:
    """One lock per running event loop. A module-level Lock() is bound to the import-time loop on Python < 3.10
    and crashes ("attached to a different loop") under asyncio.run / another loop."""
    loop = asyncio.get_running_loop()
    if _gate_state["loop"] is not loop:
        _gate_state["loop"], _gate_state["lock"] = loop, asyncio.Lock()
    return _gate_state["lock"]  # type: ignore[return-value]

STOP = set("""a an the and or but if of to in on at by for with from as is are was were be been it its this that these those he she
they we you i his her their our your not no yes after before over under about into out up down new says say said will would can could
may might has have had do does did than then so such more most less per via vs how why what who when where which while amid
der die das und oder mit von zu im in den dem des ein eine ist sind nicht auf für bei aus nach
le la les un une des du de et ou en dans pour par sur avec est sont pas
o a os as um uma uns umas e do da dos das em no na nos nas para por com que se
el los las y en con por para es son""".split())
TOKEN = re.compile(r"[\w'’-]+", re.UNICODE)


def _valid(body: bytes) -> None:
    t = body.strip()
    if not t.startswith(b"{"):          # rate-limit notice arrives as plain text
        raise ValueError("GDELT returned non-JSON (rate limited?)")


def extract_topics(articles: list, min_mentions: int = 3, max_topics: int = 20) -> list:
    """Return [(phrase, [article,...])] for n-grams (2-4 words) used in >= min_mentions distinct articles."""
    grams = defaultdict(lambda: {"forms": Counter(), "arts": {}})
    for a in articles:
        title = (a.get("title") or "").strip()
        toks = TOKEN.findall(title)
        if len(toks) < 2:
            continue
        low = [t.casefold() for t in toks]
        for n in (2, 3, 4):
            for i in range(len(toks) - n + 1):
                seg = low[i:i + n]
                if seg[0] in STOP or seg[-1] in STOP or any(len(w) < 2 for w in seg):
                    continue
                if sum(w in STOP for w in seg) > n // 2:
                    continue
                key = " ".join(seg)
                g = grams[key]
                g["forms"][" ".join(toks[i:i + n])] += 1
                g["arts"].setdefault(a.get("url") or title, a)
    cands = [(k, g) for k, g in grams.items() if len(g["arts"]) >= min_mentions]
    # prefer longer phrases; drop a phrase if a longer one contains it with (almost) the same support
    cands.sort(key=lambda kg: (-len(kg[0].split()), -len(kg[1]["arts"])))
    kept = []
    for k, g in cands:
        if any(k in k2 and len(g["arts"]) <= len(g2["arts"]) + 1 for k2, g2 in kept):
            continue
        kept.append((k, g))
    kept.sort(key=lambda kg: (-len(kg[1]["arts"]), -len(kg[0].split())))
    return [(g["forms"].most_common(1)[0][0], list(g["arts"].values())) for _, g in kept[:max_topics]]


def parse(body: bytes, country: str, source_key: str, min_mentions: int = 3) -> List[RawTopic]:
    try:
        data = json.loads(body or b"{}")
    except ValueError:
        raise CollectorError("GDELT returned invalid JSON")
    articles = data.get("articles") or []
    out = []
    for rank, (phrase, arts) in enumerate(extract_topics(articles, min_mentions), start=1):
        news = [{"title": a.get("title"), "url": a.get("url"), "source": a.get("domain")} for a in arts[:10]]
        dates = []
        for a in arts:
            try:
                dates.append(datetime.strptime(a.get("seendate", ""), "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc))
            except ValueError:
                pass
        out.append(RawTopic(keyword=phrase, country=country, source_key=source_key, source_type="gdelt",
                            source_url=API_URL, published_at=max(dates) if dates else None,
                            news=news, rank=rank, mentions=len(arts)))
    return out


async def collect(source: dict, country: str) -> tuple:
    global _last_call
    s = get_settings()
    fips = (COUNTRIES.get(country) or {}).get("gdelt")
    if not fips:
        raise CollectorError(f"no GDELT country code configured for {country}")
    params = {"query": f"sourcecountry:{fips}", "mode": "artlist", "format": "json", "sort": "datedesc",
              "maxrecords": s.gdelt_max_records, "timespan": source.get("timespan") or s.gdelt_timespan}
    async with _gate():
        wait = s.gdelt_min_interval_seconds - (time.monotonic() - _last_call)
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            body, attempts = await fetch_bytes(source.get("url") or API_URL, params, timeout=40, validator=_valid)
        finally:
            _last_call = time.monotonic()
    return parse(body, country, source["key"]), attempts


_UNSAFE_Q = re.compile(r"[^\w\s'\-]", re.UNICODE)


def build_query(topic: str, extra: Optional[str] = None) -> str:
    """User/feed text becomes a GDELT *phrase* query. Operators, quotes, parentheses and boolean keywords are stripped
    so topic text cannot inject query syntax (e.g. 'sourcecountry:' or OR)."""
    def clean(t: str) -> str:
        words = [w for w in _UNSAFE_Q.sub(" ", t or "").split() if w.lower() not in ("or", "and", "not")]
        return " ".join(words)[:80]
    parts = [clean(topic)] + ([clean(extra)] if extra else [])
    q = " ".join(f'"{p}"' for p in parts if p)
    if not q:
        raise CollectorError("empty GDELT query")
    return q


async def search(topic: str, *, extra: Optional[str] = None, timespan: Optional[str] = None, max_records: int = 25) -> list:
    """Keyword article discovery (artlist). Returns [{url,title,domain,seen_at,language,source_country}]; raises CollectorError on failure."""
    global _last_call
    s = get_settings()
    params = {"query": build_query(topic, extra), "mode": "artlist", "format": "json", "sort": "hybridrel",
              "maxrecords": max(1, min(int(max_records), 50)), "timespan": timespan or s.research_gdelt_timespan}
    async with _gate():
        wait = s.gdelt_min_interval_seconds - (time.monotonic() - _last_call)
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            body, _ = await fetch_bytes(API_URL, params, timeout=40, validator=_valid)
        finally:
            _last_call = time.monotonic()
    try:
        data = json.loads(body or b"{}")
    except ValueError:
        raise CollectorError("GDELT returned invalid JSON")
    out = []
    for a in data.get("articles") or []:
        if a.get("url") and a.get("title"):
            out.append({"url": a["url"], "title": a["title"], "domain": a.get("domain"), "seen_at": a.get("seendate"),
                        "language": a.get("language"), "source_country": a.get("sourcecountry")})
    return out
