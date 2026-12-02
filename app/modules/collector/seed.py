"""Seed countries + data sources from settings. Insert-if-missing only: edits made in MongoDB are never overwritten."""
from app.core.config import get_settings
from app.core.database import COUNTRIES, DATA_SOURCES, utcnow
from app.modules.collector.countries import COUNTRIES as COUNTRY_REF


async def seed_defaults(db) -> None:
    s, now = get_settings(), utcnow()
    for code in dict.fromkeys([c.upper() for c in s.default_countries + s.extra_countries]):
        ref = COUNTRY_REF.get(code, {"name": code, "gdelt": None})
        await db[COUNTRIES].update_one({"code": code}, {"$setOnInsert": {
            "code": code, "name": ref["name"], "gdelt_code": ref["gdelt"], "enabled": True, "created_at": now}}, upsert=True)

    base = [
        {"key": "google_trends", "type": "google_trends_rss", "name": "Google Trends - Trending Now (RSS)",
         "url": "https://trends.google.com/trending/rss", "interval_minutes": s.google_interval_minutes},
        {"key": "gdelt", "type": "gdelt", "name": "GDELT DOC 2.0 (derived headline phrases)",
         "url": "https://api.gdeltproject.org/api/v2/doc/doc", "interval_minutes": s.gdelt_interval_minutes},
    ]
    for src in base + list(s.extra_rss_sources):
        if not src.get("key") or not src.get("url"):
            continue
        doc = {"type": "rss", "name": src["key"], "interval_minutes": 30, "country": None, **src}
        await db[DATA_SOURCES].update_one({"key": doc["key"]}, {"$setOnInsert": {
            **doc, "enabled": True, "created_at": now, "last_run_at": None, "last_status": None, "last_error": None,
            "consecutive_failures": 0, "total_runs": 0}}, upsert=True)
