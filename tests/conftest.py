"""Pin test settings so a developer's local .env can't change test behaviour.
Must run before any `app` import (env vars beat .env in pydantic-settings)."""
import os

os.environ["ALLOWED_HOSTS"] = '["testserver","localhost"]'
os.environ["RATE_LIMIT_PER_MINUTE"] = "5"
os.environ["EXPOSE_DOCS"] = "false"
os.environ["MAX_BODY_BYTES"] = "65536"
os.environ["GDELT_MIN_INTERVAL_SECONDS"] = "0"
os.environ["RETRY_BASE_DELAY_SECONDS"] = "0"
os.environ["RETRY_ATTEMPTS"] = "3"
os.environ["SNAPSHOT_BUCKET_MINUTES"] = "10"
os.environ["EXTRA_COUNTRIES"] = "[]"
os.environ["EXTRA_RSS_SOURCES"] = "[]"
os.environ["ENABLE_SCHEDULER"] = "false"
os.environ["FETCH_HOST_DELAY_SECONDS"] = "0"
os.environ["OPENAI_API_KEY"] = ""
os.environ["GEMINI_API_KEY"] = ""
os.environ["ANTHROPIC_API_KEY"] = ""
os.environ["AUTO_POST_FACEBOOK"] = "false"
os.environ["WEB_REVALIDATE_URL"] = ""
os.environ["WEB_REVALIDATE_SECRET"] = ""
for _name in ("ADMIN_EMAIL", "ADMIN_TOTP_SECRET", "AUTH_SECRET", "RESEND_API_KEY", "MAIL_FROM"):
    os.environ[_name] = ""
os.environ["AUTH_LOG_CODES"] = "false"
os.environ["ADMIN_EMAIL_CODE"] = "true"      # the emailed-code flow; authenticator-only is tested by switching it off
# Social distribution: tests set their own app keys and queue source; a developer's real ones must not leak in.
os.environ["DISTRIBUTION_QUEUE_SOURCE"] = "keywords"
os.environ["DISTRIBUTION_DAY_ZONE"] = "America/New_York"
for _name in ("META_FACEBOOK_CONFIG_ID", "META_INSTAGRAM_CONFIG_ID"):
    os.environ[_name] = ""

import fakeredis.aioredis  # noqa: E402
import httpx  # noqa: E402
import pytest  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from mongomock_motor import AsyncMongoMockClient  # noqa: E402

import app.core.database as dbmod  # noqa: E402
import app.core.redis as redismod  # noqa: E402
from app.core.rate_limit import limiter  # noqa: E402
from app.modules.collector import http as chttp  # noqa: E402
from app.modules.collector.seed import seed_defaults  # noqa: E402

GOOGLE_XML = """<?xml version="1.0"?><rss xmlns:ht="https://trends.google.com/trending/rss" version="2.0"><channel>
<item><title>{a}</title><ht:approx_traffic>{ta}</ht:approx_traffic><pubDate>Tue, 1 Dec 2026 12:00:00 -0800</pubDate>
<ht:news_item><ht:news_item_title>Football match report</ht:news_item_title><ht:news_item_url>https://n.test/{a}/1</ht:news_item_url><ht:news_item_source>S1</ht:news_item_source></ht:news_item>
<ht:news_item><ht:news_item_title>More football</ht:news_item_title><ht:news_item_url>https://n.test/{a}/2</ht:news_item_url><ht:news_item_source>S2</ht:news_item_source></ht:news_item></item>
<item><title>{b}</title><ht:approx_traffic>500+</ht:approx_traffic><pubDate>Tue, 1 Dec 2026 11:00:00 -0800</pubDate></item>
<item><title>{b}</title><ht:approx_traffic>500+</ht:approx_traffic></item></channel></rss>"""


def google_xml(a="alpha", b="beta", ta="2,000+"):
    return GOOGLE_XML.format(a=a, b=b, ta=ta).encode()


@pytest.fixture
async def tdb(monkeypatch):
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "rate_limit_per_minute", 10_000)   # the rate-limit test pins 5; API tests need headroom
    db = AsyncMongoMockClient()["t"]
    dbmod._db_override = db
    redismod._override = fakeredis.aioredis.FakeRedis(decode_responses=True)
    await dbmod.ensure_trend_indexes(db)
    await seed_defaults(db)
    limiter.hits.clear()
    chttp._transport = None
    yield db
    dbmod._db_override = None
    redismod._override = None
    chttp._transport = None


@pytest.fixture
async def tclient(tdb):
    from app.main import app
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as c:
        c.db = tdb
        yield c


@pytest.fixture(autouse=True)
def _no_real_sleep(monkeypatch):
    async def fast(_):
        return None
    monkeypatch.setattr(chttp, "_sleep", fast)


@pytest.fixture(autouse=True)
def _reset_news_state(monkeypatch):
    from app.modules.news import safe_fetch
    from app.modules.research import llm as llmmod
    safe_fetch._robots.clear()
    safe_fetch._host_last.clear()
    monkeypatch.setattr(safe_fetch, "_transport", None)
    monkeypatch.setattr(safe_fetch, "_resolver", None)
    monkeypatch.setattr(llmmod, "_override", None)
