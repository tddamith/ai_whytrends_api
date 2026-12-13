"""Headlines sent in by the website, kept in `headline_articles` next to the collector's own (same id: sha1(url)[:24]).
The site reads Google Trends on its own schedule, so it links headlines the collector may never have seen."""
import asyncio
from datetime import datetime
from typing import List, Optional

from pydantic import BaseModel, Field

from app.core.database import HEADLINES, utcnow
from app.modules.collector.ingest import headline_id
from app.modules.collector.normalize import classify_category

URL = r"^https?://\S+$"


class HeadlineIn(BaseModel):
    url: str = Field(..., pattern=URL, max_length=2048)
    title: str = Field(..., min_length=1, max_length=500)
    source: str = Field("", max_length=200)
    image: str = Field("", max_length=2048)
    country: str = Field(..., pattern=r"^[A-Z]{2}$")
    keyword: str = Field(..., min_length=1, max_length=200)
    traffic: int = Field(0, ge=0)
    traffic_label: str = Field("", max_length=20)
    trend_image: str = Field("", max_length=2048)
    published_at: Optional[datetime] = None
    seen_at: Optional[datetime] = None        # set when importing older rows


async def save_headline(db, h: HeadlineIn, now: datetime) -> bool:
    """Upsert one headline; True when it is new. Never touches the collector's topic link."""
    seen = h.seen_at or now
    fields = {"title": h.title, "source": h.source,
              "trend": {"keyword": h.keyword, "approx_traffic": h.traffic, "traffic_label": h.traffic_label,
                        "published_at": h.published_at, "image": h.trend_image or None}}
    if h.image:
        fields["image"] = h.image
    res = await db[HEADLINES].update_one(
        {"_id": headline_id(h.url)},
        {"$set": fields, "$max": {"last_seen": seen}, "$min": {"first_seen": seen},
         "$setOnInsert": {"url": h.url, "country": h.country, "keyword": h.keyword,
                          "category": classify_category(h.keyword, h.title), "created_at": now},
         "$addToSet": {"countries": h.country}},
        upsert=True)
    return res.upserted_id is not None


async def save_batch(db, items: List[HeadlineIn]) -> int:
    now = utcnow()
    unique = {h.url: h for h in items}.values()   # one upsert per id, so concurrent writes cannot collide
    return sum(await asyncio.gather(*(save_headline(db, h, now) for h in unique)))
