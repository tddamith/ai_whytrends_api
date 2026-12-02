"""Google Trends 'Trending Now' RSS, one feed per country. Host is fixed; only a validated country code is interpolated."""
import re
from datetime import timezone
from email.utils import parsedate_to_datetime
from typing import List

from defusedxml import ElementTree as ET

from app.modules.collector.http import fetch_bytes
from app.modules.collector.models import CollectorError, RawTopic
from app.modules.collector.normalize import parse_traffic

FEED_URL = "https://trends.google.com/trending/rss"
NS = {"ht": "https://trends.google.com/trending/rss"}
GEO_RE = re.compile(r"^[A-Z]{2}(-[A-Z0-9]{1,3})?$")


def _https(u):
    u = (u or "").strip()
    return u if u.startswith("https://") and len(u) <= 2000 else None


def feed_url(geo: str) -> str:
    return f"{FEED_URL}?geo={geo}"


def parse(xml: bytes, country: str, source_key: str, max_news: int = 10) -> List[RawTopic]:
    try:
        root = ET.fromstring(xml)
    except Exception as e:  # noqa: BLE001
        raise CollectorError(f"invalid RSS XML: {type(e).__name__}", retryable=False)
    out, seen = [], set()
    for rank, it in enumerate(root.iterfind("./channel/item"), start=1):
        title = (it.findtext("title") or "").strip()
        if not title or title.casefold() in seen:   # duplicate inside one feed
            continue
        seen.add(title.casefold())
        try:
            published = parsedate_to_datetime(it.findtext("pubDate") or "")
            if published.tzinfo is None:
                published = published.replace(tzinfo=timezone.utc)
            published = published.astimezone(timezone.utc)
        except (TypeError, ValueError):
            published = None
        label = (it.findtext("ht:approx_traffic", namespaces=NS) or "").strip() or None
        news = [{"title": (n.findtext("ht:news_item_title", namespaces=NS) or "").strip(),
                 "url": n.findtext("ht:news_item_url", namespaces=NS),
                 "source": n.findtext("ht:news_item_source", namespaces=NS),
                 **({"image": pic} if (pic := _https(n.findtext("ht:news_item_picture", namespaces=NS))) else {})}
                for n in it.iterfind("ht:news_item", NS)][:max_news]
        image = _https(it.findtext("ht:picture", namespaces=NS)) or next((n["image"] for n in news if n.get("image")), None)
        out.append(RawTopic(keyword=title, country=country, source_key=source_key, source_type="google_trends_rss",
                            source_url=feed_url(country), approx_traffic=parse_traffic(label), traffic_label=label,
                            published_at=published, news=[n for n in news if n["url"] or n["title"]], rank=rank, image=image))
    return out


async def collect(source: dict, country: str) -> tuple:
    if not GEO_RE.match(country):
        raise CollectorError(f"invalid country code {country!r}")
    body, attempts = await fetch_bytes(source.get("url") or FEED_URL, {"geo": country})
    return parse(body, country, source["key"]), attempts
