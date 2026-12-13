from urllib.parse import quote
from functools import lru_cache
from typing import Any, Dict, List

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    @field_validator("*", mode="before")
    @classmethod
    def _comment_is_empty(cls, v: Any) -> Any:
        """`KEY=   # note` (dotenv and `docker --env-file` both hand over the note as the value) means KEY is empty."""
        return "" if isinstance(v, str) and v.lstrip().startswith("#") else v

    mongodb_uri: str = "mongodb://localhost:27017"
    mongodb_db: str = "whytrends"
    mongodb_max_pool_size: int = 50
    mongodb_server_selection_timeout_ms: int = 5000
    allowed_origins: List[str] = []
    allowed_hosts: List[str] = ["localhost", "127.0.0.1", "testserver"]
    rate_limit_per_minute: int = 60
    max_body_bytes: int = 64 * 1024
    expose_docs: bool = False

    # ---- Admin sign-in (python -m scripts.admin_setup) ----
    admin_email: str = ""
    admin_totp_secret: str = ""               # base32, shared with the authenticator app
    auth_secret: str = ""                     # 32+ characters; changing it ends every session
    resend_api_key: str = ""
    mail_from: str = ""                       # verified sender, e.g. "BuzzWhy <no-reply@your-domain>"
    auth_log_codes: bool = False              # local development only: print the emailed code in the log
    admin_email_code: bool = False           # true: an emailed code before the authenticator code (needs Resend)

    # ---- Redis (cache + distributed lock) ----
    redis_url: str = ""                       # full URL; if empty it is built from the REDIS_* parts below
    redis_host: str = "localhost"
    redis_port: int = 6379
    redis_username: str = ""
    redis_password: str = ""
    redis_db: int = 0
    cache_ttl_seconds: int = 300

    # ---- Collection engine ----
    enable_scheduler: bool = False          # run the scheduler inside the API process (dev); prod: `python -m app.worker`
    scheduler_tick_seconds: int = 30
    distribution_tick_seconds: int = 20     # how often the publishing queue checks for due posts (its own loop)
    seo_refresh_minutes: int = 30            # how often keywords are rebuilt and the website is told to refresh its sitemap
    keyword_active_hours: int = 24           # a keyword stays "active" this long after it was last seen trending
    headline_keep_days: int = 0              # 0 keeps every headline forever; above 0, older ones (no longer trending) are deleted
    web_revalidate_url: str = ""             # e.g. https://getbuzzwhy.com/api/revalidate ; empty = skip the website refresh call
    web_revalidate_secret: str = ""          # must match REVALIDATE_SECRET on the website
    collect_concurrency: int = 5
    http_timeout_seconds: float = 20.0
    retry_attempts: int = 3
    retry_base_delay_seconds: float = 1.0
    google_interval_minutes: int = 15
    gdelt_interval_minutes: int = 30
    gdelt_min_interval_seconds: float = 6.0   # GDELT asks for <= 1 request / 5 s
    gdelt_timespan: str = "6h"
    gdelt_max_records: int = 250
    snapshot_bucket_minutes: int = 10         # one snapshot per topic per bucket => re-runs never duplicate
    min_observations_for_growth: int = 3
    active_window_hours: int = 24
    default_countries: List[str] = ["US", "GB", "LK", "IN", "AU", "CA", "DE", "JP", "BR", "SG", "FR", "PK", "AE"]
    extra_countries: List[str] = []           # e.g. ["NZ","ZA"]
    # e.g. [{"key":"bbc-world","name":"BBC World","url":"https://feeds.bbci.co.uk/news/world/rss.xml","country":"GB","interval_minutes":30}]
    extra_rss_sources: List[Dict[str, Any]] = []

    # ---- News discovery & research (Phase 3) ----
    openai_api_key: str = ""                  # empty => research runs without AI (status "partial", no summary)
    openai_model: str = "gpt-4o-mini"         # any chat model that supports json_schema structured outputs
    openai_timeout_seconds: float = 60.0
    research_user_agent: str = "WhyTrendsResearchBot/1.0 (+https://whytrends.com/bot)"
    fetch_timeout_seconds: float = 10.0
    fetch_max_bytes: int = 2 * 1024 * 1024
    fetch_max_redirects: int = 4
    fetch_allowed_ports: List[int] = [80, 443]
    fetch_host_delay_seconds: float = 1.0     # politeness gap between requests to the same host
    fetch_concurrency: int = 5
    robots_cache_seconds: int = 3600
    research_max_seed_articles: int = 10
    research_max_gdelt_articles: int = 10
    research_gdelt_timespan: str = "3d"
    research_cluster_threshold: float = 0.18  # tf-idf cosine needed for a GDELT article to join the story
    research_max_chars_per_source: int = 3500 # text sent to the LLM per article
    research_reuse_hours: int = 6             # POST /research/{trend} returns a fresh completed report instead of re-running
    excerpt_chars: int = 600                  # all we persist of an article body (copyright): metadata + short excerpt
    preview_chars: int = 1200                 # extraction preview limit
    # ---- Keyword research (Phase 4). Real metrics come ONLY from the Google Ads API (KeywordPlanIdeaService) ----
    google_ads_developer_token: str = ""
    google_ads_client_id: str = ""
    google_ads_client_secret: str = ""
    google_ads_refresh_token: str = ""
    google_ads_customer_id: str = ""          # digits only, the account used to call the API
    google_ads_login_customer_id: str = ""    # manager (MCC) account id, if you access the customer through one
    google_ads_api_version: str = "v19"       # Google sunsets versions: check https://developers.google.com/google-ads/api/docs/sunset-dates
    google_ads_timeout_seconds: float = 30.0
    keywords_max_seeds: int = 20              # KeywordPlanIdeaService accepts at most 20 seed keywords
    keywords_max_ideas: int = 100
    # ---- SEO content + publishing (Phase 5/7) ----
    editorial_author_name: str = "WhyTrends Desk"
    seo_min_words_fail: int = 120
    seo_min_words_warn: int = 300
    seo_model: str = ""                       # empty = reuse OPENAI_MODEL
    web_revalidate_url: str = ""              # e.g. https://whytrends.com/api/revalidate  (called after publish/unpublish; best effort)
    web_revalidate_secret: str = ""
    public_rate_limit_per_minute: int = 240   # per client IP, public read API
    behaviour_retention_days: int = 90        # visitor events are deleted this long after they happen
    featured_image_hosts: List[str] = []      # https hosts editors may use for featured images (must match the web app IMAGE_HOSTS)
    news_sitemap_hours: int = 48              # Google News sitemap only lists articles this recent
    trusted_domains: Dict[str, str] = {       # editor-maintained priors, shown as 'editor_assigned' (NOT a fact-check)
        "reuters.com": "wire_service", "apnews.com": "wire_service", "afp.com": "wire_service",
        "bbc.com": "public_broadcaster", "bbc.co.uk": "public_broadcaster",
    }

    # ---- Social trending (Reddit public JSON; homepage 'Trending on social') ----
    social_reddit_subreddits: str = "popular" # one or several joined with '+', e.g. "news+worldnews+technology"
    social_cache_seconds: int = 300
    social_max_items: int = 50                # posts fetched from Reddit per refresh
    social_user_agent: str = "web:com.whytrends.api:v1.0 (by /u/whytrends)"  # Reddit blocks generic agents: use a descriptive one

    # ---- Social distribution · Connected accounts (official OAuth per platform) ----
    gemini_api_key: str = ""                  # https://aistudio.google.com/apikey ; empty = no post creation, default captions
    gemini_model: str = "gemini-flash-latest"
    distribution_post_cards: bool = True      # post the website's rendered card (/post-image/{id}) instead of the article photo
    distribution_redirect_url: str = ""       # the website page each platform sends the admin back to, e.g. https://getbuzzwhy.com/dashboard/distribution/accounts/callback
    distribution_token_key: str = ""          # 32+ characters; encrypts stored platform tokens. Changing it means reconnecting every account
    distribution_expiry_warn_days: int = 7
    distribution_site_url: str = ""          # public website, e.g. https://getbuzzwhy.com ; posts link to {site}/news/{slug}    # "Expires in N days" shows this long before a token runs out
    meta_app_id: str = ""                     # one Meta app serves Facebook Pages and Instagram Business
    meta_app_secret: str = ""
    meta_graph_version: str = "v21.0"

    # ---------------- social posts written by Claude (app/modules/social_posts) ----------------
    anthropic_api_key: str = ""
    claude_model: str = "claude-sonnet-5-5"
    anthropic_max_tokens: int = 1024
    auto_post_facebook: bool = False          # post a newly published article's card to the connected Page by itself
    og_render_url: str = ""                   # the website's card renderer; default: DISTRIBUTION_SITE_URL + /api/og-card
    og_render_secret: str = ""                # same value as OG_RENDER_SECRET in the website
    shared_secret: str = ""                   # one secret shared with the website; used where the two above are empty

    @model_validator(mode="after")
    def _shared_secret(self):
        self.web_revalidate_secret = self.web_revalidate_secret or self.shared_secret
        self.og_render_secret = self.og_render_secret or self.shared_secret
        return self
    # Facebook Login for Business: the configuration id (App dashboard > Facebook Login for Business > Configurations) that grants the
    # Page / Instagram permissions. When set it is sent as config_id instead of a scope list, which Business apps require.
    # Where the publishing queue picks stories from unless changed in its rules: "keywords" (scored SEO keyword list) or
    # "trending" (each country's current Google Trends list, top 10, the website's "N trending searches" per country).
    distribution_queue_source: str = "keywords"
    # The calendar day "Maximum posts per day" counts in (an IANA zone; the site's own zone by default).
    distribution_day_zone: str = "America/New_York"
    meta_facebook_config_id: str = ""
    meta_instagram_config_id: str = ""         # optional: a second configuration with the Instagram permissions
    x_client_id: str = ""
    x_client_secret: str = ""
    linkedin_client_id: str = ""
    linkedin_client_secret: str = ""
    linkedin_api_version: str = "202511"      # YYYYMM; LinkedIn retires versions after about a year
    pinterest_client_id: str = ""
    pinterest_client_secret: str = ""
    reddit_client_id: str = ""
    reddit_client_secret: str = ""


def build_redis_url(s: "Settings") -> str:
    if s.redis_url:
        return s.redis_url
    auth = ""
    if s.redis_username or s.redis_password:
        auth = f"{quote(s.redis_username, safe='')}:{quote(s.redis_password, safe='')}@"
    return f"redis://{auth}{s.redis_host}:{s.redis_port}/{s.redis_db}"


@lru_cache
def get_settings() -> Settings:
    return Settings()
