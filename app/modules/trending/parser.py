"""Pure RSS parsing: no network, no DB."""
import re
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Any, Dict, List, Optional

from defusedxml import ElementTree as ET  # no XXE / entity bombs
from fastapi import HTTPException

NS = {"ht": "https://trends.google.com/trending/rss"}


def _traffic(text: Optional[str]) -> Optional[int]:
    if not text:
        return None
    digits = re.sub(r"[^\d]", "", text)
    return int(digits) if digits else None


def parse_feed(xml_bytes: bytes, geo: str) -> List[Dict[str, Any]]:
    try:
        root = ET.fromstring(xml_bytes)
    except Exception:
        raise HTTPException(502, "Upstream returned an invalid feed")
    items = []
    for it in root.iterfind("./channel/item"):
        title = (it.findtext("title") or "").strip()
        if not title:
            continue
        try:
            published: Optional[datetime] = parsedate_to_datetime(it.findtext("pubDate") or "")
        except (TypeError, ValueError):
            published = None
        news = [{
            "title": (n.findtext("ht:news_item_title", namespaces=NS) or "").strip(),
            "url": n.findtext("ht:news_item_url", namespaces=NS),
            "source": n.findtext("ht:news_item_source", namespaces=NS),
        } for n in it.iterfind("ht:news_item", NS)][:5]
        items.append({
            "geo": geo, "title": title,
            "approx_traffic": _traffic(it.findtext("ht:approx_traffic", namespaces=NS)),
            "published_at": published, "news": news,
        })
    return items
