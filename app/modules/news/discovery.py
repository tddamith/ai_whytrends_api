"""Gather the articles for one story: the trend's own news links + GDELT keyword discovery, then group/dedupe.
Used by POST /news/discover and by the research pipeline."""
import asyncio
import logging
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from app.core.config import get_settings
from app.modules.collector.models import CollectorError
from app.modules.collector.sources import gdelt
from app.modules.news import grouping
from app.modules.news.service import Article, acquire, article_id, normalize_url
from app.modules.news.textsim import tokens

log = logging.getLogger(__name__)


@dataclass
class Gathered:
    articles: List[Article]
    info: Dict[str, Dict[str, Any]]
    steps: List[Dict[str, Any]] = field(default_factory=list)
    gdelt_status: str = "skipped"


def _extra_terms(titles: List[str], topic: str) -> Optional[str]:
    topic_words = set(tokens(topic))
    grams: Counter = Counter()
    for t in titles:
        w = [x for x in tokens(t) if x not in topic_words]
        grams.update(set(zip(w, w[1:])))
    common = [g for g, n in grams.most_common(3) if n >= 2]
    return " ".join(common[0]) if common else None


def _step(steps: List[dict], name: str, status: str, detail: str = "") -> None:
    from app.core.database import utcnow
    steps.append({"step": name, "status": status, "detail": detail, "at": utcnow().isoformat()})


async def gather(topic: str, seeds: List[Dict[str, Any]], use_gdelt: bool, steps: Optional[List[dict]] = None) -> Gathered:
    s, steps = get_settings(), steps if steps is not None else []
    seen, seed_inputs = set(), []
    for n in seeds:
        url = (n.get("url") or "").strip()
        if url and article_id(url) not in seen and len(seed_inputs) < s.research_max_seed_articles:
            seen.add(article_id(url))
            seed_inputs.append(n)
    arts = list(await asyncio.gather(*[acquire(n["url"], hint_title=n.get("title"), hint_source=n.get("source"), via="trend") for n in seed_inputs]))
    ok = sum(1 for a in arts if a.rec["fetch_status"] == "ok")
    _step(steps, "fetch_trend_articles", "ok" if ok else "warning", f"{ok}/{len(arts)} articles readable")

    gstatus = "skipped"
    if use_gdelt:
        try:
            extra = _extra_terms([a.rec.get("title") or "" for a in arts], topic)
            found = await gdelt.search(topic, extra=extra, max_records=25)
            per_domain: Counter = Counter()
            picks = []
            for f in found:
                aid = article_id(f["url"])
                dom = (f.get("domain") or "").lower()
                if aid in seen or per_domain[dom] >= 2:
                    continue
                seen.add(aid)
                per_domain[dom] += 1
                picks.append(f)
                if len(picks) >= s.research_max_gdelt_articles:
                    break
            more = await asyncio.gather(*[acquire(f["url"], hint_title=f["title"], hint_source=f.get("domain"), via="gdelt") for f in picks])
            arts.extend(more)
            gstatus = "ok"
            _step(steps, "gdelt_discovery", "ok", f"{len(found)} candidates, {len(picks)} fetched")
        except CollectorError as e:
            gstatus = "failed"
            _step(steps, "gdelt_discovery", "warning", f"GDELT unavailable: {str(e)[:150]} (continuing with the trend's own articles)")
        except Exception as e:  # noqa: BLE001
            gstatus = "failed"
            log.exception("gdelt discovery failed")
            _step(steps, "gdelt_discovery", "warning", f"GDELT error: {type(e).__name__}")
    info = grouping.group(arts)
    in_story = sum(1 for a in arts if info[a.id]["in_story"])
    dups = sum(1 for a in arts if info[a.id]["syndication_of"])
    _step(steps, "group_and_dedupe", "ok", f"{in_story} in story, {dups} duplicate/syndicated copies")
    return Gathered(arts, info, steps, gstatus)
