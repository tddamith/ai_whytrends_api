"""Data layer: MongoDB connection (PyMongo async). One client per process."""
from datetime import datetime, timezone
from typing import Optional

from pymongo import AsyncMongoClient
from pymongo.asynchronous.database import AsyncDatabase

from app.core.config import get_settings

_client: Optional[AsyncMongoClient] = None
_db_override = None  # tests inject a mock database here

# Collections used by the service itself
API_KEYS = "api_keys"
AUDIT_LOG = "ai_audit_log"
COUNTRIES = "countries"
TOPICS = "trending_topics"
SNAPSHOTS = "trending_snapshots"
DATA_SOURCES = "data_sources"
COLLECTION_LOGS = "collection_logs"
NEWS_ARTICLES = "news_articles"
RESEARCH_REPORTS = "research_reports"
KEYWORDS = "keywords"
KEYWORD_RUNS = "keyword_runs"
KEYWORD_SNAPSHOTS = "keyword_snapshots"
SEO_ARTICLES = "seo_articles"
SEO_REVISIONS = "seo_article_revisions"
HEADLINES = "headline_articles"          # every news headline the collector has seen (one doc per URL, kept)
TREND_KEYWORDS = "trend_keywords"        # SEO keyword list derived from trending topics, refreshed every SEO_REFRESH_MINUTES
ARTICLE_VIEWS = "article_views"          # {_id: article key (story slug or article id), views, first_view_at, last_view_at}
SCHEDULER_STATE = "scheduler_state"      # last run + result of periodic jobs


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def aware(dt: Optional[datetime]) -> Optional[datetime]:
    """Mongo/mongomock may hand back naive UTC datetimes; normalise before comparing in Python."""
    return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=timezone.utc)


async def aggregate(coll, pipeline: list, length: int = 500) -> list:
    """Run an aggregation on BOTH the real PyMongo async collection (aggregate() is a coroutine that returns the cursor)
    and the in-memory test double (aggregate() returns the cursor directly)."""
    import inspect
    cur = coll.aggregate(pipeline)
    if inspect.isawaitable(cur):
        cur = await cur
    return await cur.to_list(length=length)


def get_db() -> AsyncDatabase:
    """FastAPI dependency / helper returning the database handle."""
    global _client
    if _db_override is not None:
        return _db_override
    if _client is None:
        s = get_settings()
        _client = AsyncMongoClient(
            s.mongodb_uri,
            serverSelectionTimeoutMS=s.mongodb_server_selection_timeout_ms,
            maxPoolSize=s.mongodb_max_pool_size,
            retryWrites=True,
            tz_aware=True,   # datetimes come back timezone-aware (UTC)
            appname="whytrends-ai-api",
        )
    return _client[get_settings().mongodb_db]


async def init_db() -> None:
    """Verify connectivity and create indexes (idempotent)."""
    db = get_db()
    await db.command("ping")
    await db[API_KEYS].create_index("key_hash", unique=True)
    await db[AUDIT_LOG].create_index([("created_at", -1)])
    await ensure_trend_indexes(db)
    from app.modules.collector.seed import seed_defaults  # local import avoids a cycle
    await seed_defaults(db)


async def ensure_trend_indexes(db) -> None:
    await db[COUNTRIES].create_index("code", unique=True)
    await db[DATA_SOURCES].create_index("key", unique=True)
    t = db[TOPICS]
    await t.create_index([("country", 1), ("last_seen", -1)])
    await t.create_index([("normalized_keyword", 1)])
    await t.create_index([("category", 1), ("last_seen", -1)])
    await t.create_index([("last_seen", -1)])
    # one snapshot per topic/source/time-bucket: this is what makes ingestion idempotent
    await db[SNAPSHOTS].create_index([("topic_id", 1), ("source", 1), ("bucket", 1)], unique=True)
    await db[SNAPSHOTS].create_index([("topic_id", 1), ("observed_at", -1)])
    await db[NEWS_ARTICLES].create_index([("trend_ids", 1), ("created_at", -1)])
    await db[NEWS_ARTICLES].create_index([("domain", 1)])
    await db[NEWS_ARTICLES].create_index([("content_hash", 1)])
    await db[RESEARCH_REPORTS].create_index([("trend_id", 1), ("created_at", -1)])
    await db[RESEARCH_REPORTS].create_index([("status", 1)])
    await db[KEYWORDS].create_index([("research_id", 1), ("geo", 1), ("language", 1)])
    await db[KEYWORDS].create_index([("opportunity_score", -1)])
    await db[KEYWORD_RUNS].create_index([("research_id", 1), ("started_at", -1)])
    await db[KEYWORD_SNAPSHOTS].create_index([("keyword_id", 1), ("day", 1)], unique=True)
    await db[SEO_ARTICLES].create_index("slug", unique=True)
    await db[SEO_ARTICLES].create_index([("publication.state", 1), ("live.published_at", -1)])
    await db[SEO_ARTICLES].create_index([("research_id", 1), ("created_at", -1)])
    await db[SEO_ARTICLES].create_index([("status", 1), ("updated_at", -1)])
    await db[SEO_REVISIONS].create_index([("article_id", 1), ("rev", 1)], unique=True)
    await db[HEADLINES].create_index([("last_seen", -1)])
    await db[HEADLINES].create_index([("topic_id", 1)])
    await db[HEADLINES].create_index([("country", 1), ("last_seen", -1)])
    await db[TREND_KEYWORDS].create_index([("active", 1), ("rank_score", -1)])
    await db[TREND_KEYWORDS].create_index([("slug", 1)])
    await db[COLLECTION_LOGS].create_index([("started_at", -1)])
    await db[COLLECTION_LOGS].create_index([("run_id", 1)])


async def close_db() -> None:
    global _client
    if _client is not None:
        await _client.close()
        _client = None
