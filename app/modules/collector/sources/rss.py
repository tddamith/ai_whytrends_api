"""Generic, admin-configured RSS/Atom feeds. Every entry becomes a topic whose keyword is the headline."""
import ipaddress
from datetime import timezone
from email.utils import parsedate_to_datetime
from typing import List
from urllib.parse import urlparse

from defusedxml import ElementTree as ET

from app.modules.collector.http import fetch_bytes
from app.modules.collector.models import CollectorError, RawTopic

ATOM = "{http://www.w3.org/2005/Atom}"


def validate_feed_url(url: str) -> None:
    """Feed URLs come from config/DB (never from API callers). Still refuse non-http(s) and private/loopback literals."""
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise CollectorError("RSS url must be http(s)")
    host = u.hostname
    if host == "localhost" or host.endswith(".local") or host.endswith(".internal"):
        raise CollectorError("RSS host not allowed")
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            raise CollectorError("RSS host not allowed")
    except ValueError:
        pass


def _date(text):
    if not text:
        return None
    try:
        d = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        from datetime import datetime
        try:
            d = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def parse(xml: bytes, source: dict, max_items: int = 50) -> List[RawTopic]:
    try:
        root = ET.fromstring(xml)
    except Exception as e:  # noqa: BLE001
        raise CollectorError(f"invalid RSS XML: {type(e).__name__}")
    country, name, out, seen = source["country"], source.get("name", source["key"]), [], set()
    entries = list(root.iterfind(".//item")) or list(root.iterfind(f".//{ATOM}entry"))
    for rank, e in enumerate(entries[:max_items], start=1):
        title = (e.findtext("title") or e.findtext(f"{ATOM}title") or "").strip()
        if not title or title.casefold() in seen:
            continue
        seen.add(title.casefold())
        link = e.findtext("link") or (e.find(f"{ATOM}link").get("href") if e.find(f"{ATOM}link") is not None else None)
        cat = (e.findtext("category") or "").strip() or None
        out.append(RawTopic(keyword=title[:200], country=country, source_key=source["key"], source_type="rss",
                            source_url=source["url"], published_at=_date(e.findtext("pubDate") or e.findtext(f"{ATOM}updated")),
                            news=[{"title": title, "url": link, "source": name}], rank=rank, category=cat))
    return out


async def collect(source: dict, country: str) -> tuple:
    validate_feed_url(source["url"])
    body, attempts = await fetch_bytes(source["url"])
    return parse(body, {**source, "country": source.get("country") or country}), attempts
