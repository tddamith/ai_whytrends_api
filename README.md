# WhyTrends AI API

FastAPI service giving AI agents scoped, read-only, audited access to MongoDB data.

```
app/
  main.py              app factory + lifespan
  api/router.py        mounts every module (add a module = one line)
  core/                config, database, middleware, rate_limit   (shared infra)
  modules/
    auth/              API-key hashing, Principal, dependencies (authenticate / scopes)
    ai_gateway/        policy (allowlist) · schemas · service (query builder) · router
    trending/          legacy single-country RSS endpoint (/ai/v1/trending/{geo})
    collector/         Phase 2 engine: sources (google_rss, gdelt, rss) · normalize · ingest · metrics
                       · service (orchestrator, locks, logs) · scheduler · seed
    trends/            Phase 2 read API (/api/v1/trends/*): schemas · service · router
    news/              Phase 3: safe_fetch (SSRF+robots) · extract · grouping · reliability · sensitivity · router
    research/          Phase 3: llm (OpenAI) · analysis (verification) · pipeline · router
    keywords/          Phase 4: ads_client (Google Ads REST) · seeds · classify · scoring · service · router (+CSV)
    seo/               Phase 5/7: services (research, content, metadata, headings, links, quality) · generation · publishing · router · public + editorial API
    health/
  worker.py            `python -m app.worker` - runs the scheduler as its own process
scripts/create_key.py  mint an API key
tests/
```

Each module owns `router.py` (HTTP), `schemas.py` (I/O models), `service.py` (logic).
Modules depend on `core/` and `auth/`, never on each other's routers.

Run: `cp .env.example .env && .venv/bin/uvicorn app.main:app --reload`
Test: `.venv/bin/pytest`


## Phase 2: global trending-topics collection engine

**Sources** - Google Trends "Trending Now" RSS (one feed per country), GDELT DOC 2.0, and any extra RSS feeds.
**Storage** - MongoDB collections `countries`, `trending_topics`, `trending_snapshots`, `data_sources`, `collection_logs`. **Cache/locks** - Redis.

```
scheduler/worker ─► per-source Redis lock ─► fetch (retry+backoff) ─► parse ─► normalise ─► ingest
                                                     │                                     ├─ trending_topics   (first_seen, last_seen, observation_count, growth)
                                                     └─ collection_logs / data_sources      └─ trending_snapshots (one per topic/source/10-min bucket)
```

**Run**
```
.venv/bin/uvicorn app.main:app --reload          # API
.venv/bin/python -m app.worker                   # scheduler (or ENABLE_SCHEDULER=true for dev)
.venv/bin/python -m scripts.create_key dashboard trends:read trends:collect
```

**Endpoints** (header `X-API-Key`; scopes `trends:read`, `trends:collect`)
| | |
|---|---|
| `GET /api/v1/trends` | filters `country category source q active_only hours`, `sort order`, `page page_size` |
| `GET /api/v1/trends/{id}` | detail incl. related news |
| `GET /api/v1/trends/history/{id}?hours=168` | snapshots + frequency/growth |
| `GET /api/v1/trends/worldwide/top10` | unofficial cross-country view (see below) |
| `GET /api/v1/trends/countries` · `/statistics` | |
| `POST /api/v1/trends/collect` | 202, runs in background; 409 if one is running. Body `{countries?, sources?}` |
| `GET /api/v1/trends/collect/status` | run state, per-source health, recent error logs |

**How the rules are honoured**
- `approx_traffic` is stored as the source's **lower-bound bucket** ("2,000+" -> 2000) and labelled as such; it is never called search volume.
- Metrics are **per country**. A topic's country is where it trends, not where the event happened.
- `worldwide/top10` ranks by *number of tracked countries* a topic is currently trending in (tie-break: highest single-country bucket, then news). It returns the per-country breakdown, **never a summed or invented worldwide volume**, and carries a `methodology` string stating it is not an official global Google ranking.
- GDELT returns articles, not trends: topics are **derived** recurring headline phrases with `mentions`, no traffic. Phrase extraction is word-based, so it works poorly for languages without spaces (Japanese, Chinese).
- Categories are keyword heuristics, flagged `category_source: "inferred"` unless a feed provides one.
- Growth/frequency are returned only with enough observations (`MIN_OBSERVATIONS_FOR_GROWTH`), otherwise `growth_status: "insufficient_data"`.

**No duplicate ingestion**: topic `_id` = hash(country + normalised keyword); snapshots are unique per (topic, source, time-bucket) via a unique index, so re-running a collection (or two workers racing) adds nothing. Observation counters only increase when a snapshot is genuinely new. `first_seen`/`last_seen` use `$min`/`$max`, so late or backfilled data can't move them the wrong way.

**Reliability**: per-attempt retry with exponential backoff + jitter and `Retry-After` support (timeouts, 429, 5xx; not 4xx), one failing country never stops the rest, per-source Redis locks, every attempt logged to `collection_logs`, source health on `data_sources`. Redis down = uncached but working.

**Tests**: `.venv/bin/pytest` (mocked HTTP, in-memory Mongo, fakeredis).


## Phase 3: AI news discovery and research agent

`POST /api/v1/research/{trend_id}` (202) -> background pipeline -> `GET /api/v1/research/{id}`.
```
trend news URLs ─┐
GDELT keyword search ─┴► SSRF-safe fetch (robots.txt, no paywall bypass) ► trafilatura/bs4 ► group into one story ► dedupe/syndication
   ► reliability signals ► sensitivity check ► OpenAI (strict JSON schema, article text = untrusted data) ► code verifies every quote ► report
```
| Endpoint | Scope |
|---|---|
| `POST /api/v1/news/discover` (trend_id **or** `{geo,title,approx_traffic,news[]}`) | `news:discover` |
| `GET /api/v1/news`, `GET /api/v1/news/{id}` | `news:read` |
| `POST /api/v1/news/extract` `{url}` (preview, not stored) | `news:extract` |
| `POST /api/v1/research/{trend_id}`, `POST /api/v1/research/{id}/retry` | `research:run` |
| `GET /api/v1/research`, `GET /api/v1/research/{id}` | `research:read` |
| `POST /api/v1/research/{id}/review` (human sign-off) | `research:review` (keep off the dashboard key) |

**Safety rules, and where they are enforced**
- *SSRF*: `news/safe_fetch.py`. http/https only, port allow-list, no credentials, every DNS answer must be public (blocks private, loopback, link-local/cloud metadata, CGNAT, IPv4-mapped IPv6, numeric/octal/hex hosts), connection pinned to the validated IP (Host + SNI keep the name), redirects re-validated per hop, size/time caps. 50 tests incl. DNS-rebinding and redirect-to-private cases.
- *robots.txt / terms*: checked before every hop; unreachable or 401/403 robots = disallowed; honest `User-Agent`; per-host delay and Crawl-delay; `noai` meta/header excludes the text from AI.
- *Paywalls*: detected (JSON-LD, markers, subscribe prompts) and **never bypassed**; text is discarded, metadata kept.
- *Copyright*: only metadata + a ~600-char excerpt + hashes are stored; full text lives in memory for the run.
- *No fabrication*: facts are shown only if their quote occurs verbatim in the cited source (checked in code, `research/analysis.py`); "verified" needs 2 independent publishers (syndicated copies collapse into their origin); entities/locations must literally appear in a source; unreadable sources keep feed metadata flagged `metadata_source: trend_feed`.
- *Prompt injection*: article text is fenced as data, instruction-like text is detected and the source excluded, output is schema-constrained and re-verified.
- *Sensitive news*: death/violence/war/elections/health/disaster/legal/financial rules set `needs_review`; only `research:review` can approve.
- Without `OPENAI_API_KEY` the report finishes `partial` (no summary, no facts) instead of guessing.

`tests/`: `test_ssrf_and_fetch.py`, `test_extract_and_grouping.py`, `test_research_analysis.py`, `test_research_flow.py`.


## Phase 4: Google keyword research engine

`POST /api/v1/keywords/research {research_id, geo?, language?}` (needs a **completed** report) -> seeds from verified material -> Google Ads `generateKeywordIdeas` -> classify -> score -> persist.

| Endpoint | Scope |
|---|---|
| `POST /api/v1/keywords/research` | `keywords:research` |
| `GET /api/v1/keywords` (filters: research_id, geo, language, intent, classification, kind=google\|generated\|trends_rss, q, min_volume, min_relevance, selection, sort, page) | `keywords:read` |
| `GET /api/v1/keywords/{id}`, `GET /api/v1/keywords/history/{id}`, `GET /api/v1/keywords/opportunities`, `GET /api/v1/keywords/export` (CSV) | `keywords:read` |
| `POST /api/v1/keywords/{id}/selection {role: primary\|secondary\|none}` | `keywords:select` |

**Integrity rules**
- Search volume, competition, competition index and monthly history exist **only** when Google returned them, stored verbatim (`metrics`, `metrics_source: google_ads_keyword_planner`). Absent = `null`, never `0` or an estimate.
- Generated seeds (combinations, question templates) and Trends-RSS candidates are stored **without metrics**, flagged (`origin`, `ai_generated`), and have no opportunity score.
- Seeds come only from verified material: the trend topic, grounded entities/location, the headline of the most reliable used source. Unverified locations and unused sources never seed keywords.
- **Competition is advertiser (paid) competition**, not content/SEO difficulty. We have no content-competition data and do not invent it.
- Opportunity score = documented weights (relevance .40, volume .30, ad competition .15, intent .10, country .05); returned with its breakdown. Single generic words are not recommended when multi-word keywords exist.
- **Google Trends API**: always reported `not_configured`. No contract was assumed. **RSS fallback** adds related Trending Now topics (no volume) when Google metrics are unavailable.
- CSV export neutralises spreadsheet formula injection. Re-running research never duplicates keywords or same-day snapshots and keeps a person's selection.

**Not verified against real Google credentials** (none were available): request/response handling is tested against mocked Google responses in the documented shape (`tests/test_keywords.py`). Confirm `GOOGLE_ADS_API_VERSION`, the geo/language constants in `ads_client.py`, and your account's access before relying on it.


## Phase 5: AI SEO content engine

`POST /api/v1/seo/generate {research_id}` (completed report + keyword research) -> background writer -> editable article with revisions.

| Endpoint | Scope |
|---|---|
| `POST /api/v1/seo/generate`, `POST /api/v1/seo/{id}/regenerate` | `seo:generate` |
| `GET /api/v1/seo`, `GET /api/v1/seo/{id}`, `GET .../revisions[/{n}]` | `seo:read` |
| `PUT /api/v1/seo/{id}` (optimistic `expected_revision`), `POST .../quality-check`, `POST .../status` (draft -> pending_review), `POST .../revisions/{n}/restore` | `seo:write` |
| `POST .../status` to `approved` / `rejected` | `seo:review` |
| `POST .../publish` (now or `publish_at`), `POST .../unpublish` | `seo:publish` |

Services (`modules/seo/services.py`): **ContentResearchService** (only verified / single-source facts, conflicts, used sources, keyword set), **SEOContentService** (OpenAI Pydantic structured output, `llm.py`; rules-based fact sheet when no key), **MetadataGenerationService** (title <= 60, meta <= 155, unique slug), **HeadingGenerationService**, **InternalLinkSuggestionService** (only published articles and category/country pages), **ContentQualityService** (code, not AI).

Statuses: `draft -> pending_review -> approved | rejected`, `published`. Any edit returns the article to `draft` (approval is voided). Approval requires a **passing quality check on the current revision**: every number and quotation must appear in the facts/source quotes, no keyword stuffing, no clickbait, sources attributed, conflicts disclosed, not copied from source excerpts. HTML is sanitised with an allow-list (nh3).

## Phase 7: publishing and the public API

Publishing copies the approved working copy into an immutable **`live` snapshot**; the public API reads only that. So drafts, rejected, scheduled and unpublished articles, and edits to a live article, are never exposed.

- `publish` now or `publish_at` (timezone-aware, future). `publish_due()` runs in the scheduler tick (`python -m app.worker` or `ENABLE_SCHEDULER=true`) and **re-validates**: an article edited after scheduling is skipped, not published.
- Editing a published article never changes the live page; re-approve and `publish` again to update it (the original publication date is kept). Renaming the slug leaves a redirect from the old URL. `unpublish` hides it everywhere.
- After publish / unpublish the API POSTs `{slugs}` to `WEB_REVALIDATE_URL` (header `x-revalidate-secret`) so the Next.js cache refreshes immediately.
- **Public read-only API** (no key, per-IP rate limit, cached): `GET /api/public/v1/articles` (`category`, `country`, `tag`, `q`, `breaking`, `page`), `/articles/{slug}`, `/articles/{slug}/related`, `/categories`, `/countries`, `/trending[?country=]`, `/trending/countries`, `/sitemap`; and `/api/public/v1/editorial/articles[/{slug}]` in the web app's `StoryContent` shape. Responses are built through explicit whitelists.

**Verified by tests, not against real OpenAI**: generation is tested with a fake structured-output model (`tests/test_seo.py`); set `OPENAI_API_KEY` and review the first real drafts.

## Homepage: Trending on social

`GET /api/public/v1/social/trending?limit=10` (public, no key, per-IP rate limit, `limit` 1-25). Source is Reddit's public JSON (`SOCIAL_REDDIT_SUBREDDITS`, default `popular`; use `news+worldnews` to narrow). NSFW and stickied posts are dropped, results are sorted by score, and only whitelisted fields are returned (`id, title, subreddit, url, domain, score, comments, thumbnail, flair, created_at, platform`). Cached in Redis for `SOCIAL_CACHE_SECONDS`. If Reddit is unreachable or blocks the server's IP the endpoint returns `503` + `Retry-After`; the site should hide the section. Code: `app/modules/social/`.

## Headlines in the database + automatic SEO upkeep (every 30 minutes)
- **Every headline is saved.** The collector writes each news item of each trending topic to `headline_articles` (one doc per URL, `_id` = first 24 hex of sha1(url), the same id the website puts in `/news/{slug}-{id}`). Nothing is deleted unless `HEADLINE_KEEP_DAYS` > 0 (default 0 = forever). The website also sends every headline it links with `POST /api/v1/headlines` (scope `news:discover`, up to 50 per call); `python -m scripts.import_trend_archive <trend-archive.json>` copies its older local archive in. `GET /api/public/v1/headlines/{id}` returns one, so a story page still opens after it leaves the live feed.
- **Every `SEO_REFRESH_MINUTES` (default 30) the worker** (`python -m app.worker`, or `ENABLE_SCHEDULER=true`) runs `modules/seo/auto.py`: rebuilds `trend_keywords` from the stored topics (merged across countries, `active` while seen in the last `KEYWORD_ACTIVE_HOURS`), prunes old headlines, then POSTs `WEB_REVALIDATE_URL` with `x-revalidate-secret: WEB_REVALIDATE_SECRET` so the website rebuilds its sitemap and trend pages. Result and time are stored in `scheduler_state` (`_id: seo_refresh`). Safe with several workers (Redis lock).
- `GET /api/public/v1/seo/keywords?limit=&country=` lists the active keywords. Traffic is Google Trends' lower-bound bucket, **not** search volume (that needs Google Ads, see Phase 4).
- Needs the worker running continuously in production. `ENABLE_SCHEDULER` is false by default.

## Batch articles: `python -m scripts.batch_articles`
Creates many original articles through the normal pipeline (research -> keywords -> AI draft -> quality check, optionally approve + scheduled publish), using the HTTP API so every scope and the quality gate still apply. Needs the API running and `PUBLISH_API_KEY` (env var or `../ai_whytrends_web/.env.local`) with `trends:read research:run keywords:research seo:generate seo:write seo:review seo:publish`.
- No flags: dry run, lists the topics it would use (most-searched, 2+ news items, spread over categories, sensitive and vague topics skipped).
- `--run --count N`: writes drafts and leaves them `pending_review` for an editor.
- `--run --publish --per-day 3`: also approves articles that pass the check (400+ words) and schedules them, 3 a day. Failing ones stay drafts.
- Results are written to `scripts/batch_report.json`. Start small: `--run --count 3`, read the drafts, then scale up.

## Admin sign-in (`/api/v1/admin-auth/*`)
One owner account: emailed 6-digit code, then an authenticator code, then a server-side session. Called by the website's server only, with a key holding `admin:auth`.

| `POST` | body | `status` |
|---|---|---|
| `/email-code` | `email remember previous ip` | `sent` (+`challenge`), `bad_email`, `locked`, `mail_failed` |
| `/verify-code` | `token code ip` | `ok` (+`pending`), `wrong` (+`tries_left`), `expired`, `locked` |
| `/verify-totp` | `token code ip` | `ok` (+`session max_age remember`), `wrong`, `expired`, `locked` |
| `/session` | `token` | returns `{configured, valid}` |
| `/sign-out` | `token` | 204 |

Setup: `.venv/bin/python -m scripts.admin_setup`, put the lines in `.env`, add Resend settings (or `AUTH_LOG_CODES=true` locally), restart. Limits (15 minutes): 5 wrong tries per address, 30 in total; 5 code emails per address, 20 in total. Codes last 10 minutes and work once; sessions last 8 hours or 30 days. Code: `app/modules/admin_auth/`.

## Social distribution · Connected accounts (`/api/v1/distribution/*`)
Backs the website's `/dashboard/distribution/accounts`. Called by the website's server only, with a key holding `distribution:accounts` **and** the admin's session token in `X-Admin-Session` (401 without a valid one).

| Method | Path | body | returns |
|---|---|---|---|
| `GET` | `/accounts` | | `accounts[]` (`id platform name kind workspace status access_until expires_in_days last_sync_at connected_at last_error`), `platforms[]` (`configured`), `summary` |
| `POST` | `/accounts/connect` | `platform workspace` | `ok` + `authorize_url` (send the browser there), `not_configured` |
| `POST` | `/oauth/callback` | `state code error` (from the callback page's query) | `ok` + `accounts`, `expired`, `denied`, `platform_error`, `no_accounts` |
| `POST` | `/accounts/{id}/sync` | | `result` `ok` / `reconnect_needed` / `platform_error` + `account` |
| `POST` | `/accounts/{id}/reconnect` | | same as connect |
| `PATCH` | `/accounts/{id}` | `workspace` | the account |
| `DELETE` | `/accounts/{id}` | | `deleted`, `revoked_at_platform` (false: also remove the app in the platform's settings) |

`status`: `connected`, `expiring` (access ends within `DISTRIBUTION_EXPIRY_WARN_DAYS`), `reconnect_needed` (revoked, or expired with no refresh token). Official OAuth only: Facebook Pages + Instagram Business (one Meta app), X (PKCE), LinkedIn Pages, Pinterest, Reddit. Tokens are encrypted with `DISTRIBUTION_TOKEN_KEY` and never returned. **Meta (Facebook / Instagram) setup:** the app needs the Page permissions (`pages_show_list`, `pages_read_engagement`, `pages_manage_posts`; Instagram adds `instagram_basic`, `instagram_content_publish`, `business_management`) added in its use cases. A Business-type app also needs a *Facebook Login for Business* configuration with those permissions: put its id in `META_FACEBOOK_CONFIG_ID` (and optionally `META_INSTAGRAM_CONFIG_ID`), and the sign-in sends `config_id` instead of `scope`. Without that, Facebook answers "Invalid Scopes". The OAuth `state` works once, for 10 minutes, in the admin session that started it. Settings: `.env.example`. Code: `app/modules/distribution/`.

## Social distribution · Overview (`GET /api/v1/distribution/overview`)
Backs the website's `/dashboard/distribution`. Key scope `distribution:queue` + `X-Admin-Session`. Read-only; nothing calls a platform.

Returns `autopilot` (paused, last run, next rebuild), `accounts` (`summary`, `attention[]` expiring / reconnect needed, `queued_affected` = upcoming posts on those accounts), `kpis` (`articles_7d` and `articles_prev_7d` = distinct articles with a published send, `scheduled` + `next_at`, `published_7d`, `failed_7d`, `missed_7d`, `success_rate`), `upcoming[]` (next 5 slots not started: article, keyword, country, platforms, state), `activity[]` (last 8 finished sends), `platforms[]` (healthy accounts, published / failed in 7 days) and `setup` (accounts connected, countries chosen + on, accounts tied to a country, pace rules saved, autopilot on). Reach, engagement and clicks are not collected. Code: `app/modules/distribution/overview.py`.

## Social distribution · Publishing queue (`/api/v1/distribution/queue`)
Backs `/dashboard/distribution/queue`. Key scope `distribution:queue` + `X-Admin-Session`. Every action returns the full page data (same as `GET`).

| Method | Path | body |
|---|---|---|
| `GET` | `` | → `autopilot` (paused, last run, next rebuild, published/failed today), `rules`, `countries[]` (on, accounts, trending count), `hours[]` (3 × items with rank, slot, keyword, article, score + `parts`, `sends[]` per account with status, `state`), `skipped[]` (with reason), `rising[]`, `runs[]` today |
| `POST` | `/pause` | `paused` |
| `POST` | `/rebuild` | |
| `PUT` | `/countries/{code}` | `on` (`WW` = Worldwide accounts) |
| `PUT` | `/rules` | any of `weights{volume,growth,freshness,coverage} threshold per_hour gap_minutes hours_ahead source top_n max_per_day`. `max_per_day` 0–200 (0 = no limit): stories per calendar day in `DISTRIBUTION_DAY_ZONE` (default America/New_York); one story counts once however many accounts it goes to, posts already out or scheduled that day count, failed / missed ones don't; slots past the limit stay empty (skip reason "Daily limit reached"); `autopilot.posts_today` shows the count. `gap_minutes` 5–60; `per_hour × gap_minutes` must fit in an hour (422 otherwise), so slots never spill into the next hour. |
| `POST` | `/items/{id}/skip` | (409 once it is going out) |
| `PUT` | `/keywords/{id}/pin` | `pinned` |
| `POST` | `/items/{id}/generate` | → page + `gemini` (true: written by Gemini via the creator; false: no `GEMINI_API_KEY`, the default caption was saved). Rows carry `written`. |
| `POST` | `/items/{id}/publish-now` | `key` (idempotency key, 8–64 of `A-Za-z0-9_-`, one per click) → page + `repeat`. Sends this item now (or its failed / missed sends again: Retry), even while paused; other items keep their slots. Same key again = no action; 409 when nothing is left to send or no account is connected. |

How it runs: the scheduler (`python -m app.worker`) rebuilds once an hour and sends due posts each tick. A keyword is queued only with a published BuzzWhy article, a country that is on, a healthy account, no share in the last 24 hours, and score ≥ threshold (pins skip the threshold). Score = weighted volume (Google Trends traffic bucket, log scale), growth (collector history; 50 when unknown), freshness, coverage (headline count). Accounts are matched to countries by their workspace (`Worldwide`, `Sri Lanka`, `LK`, `USA`…). Slots already due or sending are locked. **Starts paused**: nothing is posted until Resume. Paused posts show `held`; ones held over 2 hours are dropped as `missed`, never posted late. Posting: Facebook Page, Instagram (needs the article's featured image), X, LinkedIn Page, Reddit (the account's own profile); Pinterest is listed under `not_sent` (board choice not built). Captions (`providers.caption`): `Why is “Keyword” trending?`, the headline, `👉 Read why it’s trending` (with the link on X and Instagram, which have no link card; X counts it as 23 characters), then `#Keyword #Trending #BuzzWhy`; within each platform's limit the headline is shortened first, then the hashtags and the hook are dropped. Reddit and Pinterest titles stay the plain headline. The keyword hashtag sits on the caption's first line (also added to Gemini / hand-written captions). **Facebook posts are photo posts**: the creator's post card, else the website's share card `/og/news/{slug}`, else the story photo, with the link in the caption; a refused picture tries the next, and only when all fail is it a link post (a network error is never retried, so nothing posts twice). **Story per keyword:** a written BuzzWhy article when one exists; otherwise the keyword's newest trending headline from `headline_articles` (the website's "Top stories", linked as `{DISTRIBUTION_SITE_URL}/news/{kebab-title}-{headline id}`, same slug rule as the website's `articleSlug`), preferring a country that is on in the keyword's own order (USA gets a US story), then one with a picture. Items carry `article.source` `article` / `headline`. **Source:** `DISTRIBUTION_QUEUE_SOURCE` (or `source` via `PUT /queue/rules`): `keywords` (default; scored keyword list) or `trending` (each turned-on country's current Google Trends list from `trending_topics`, top `top_n` = 10 by traffic then newest, the website's "N trending searches" per country; each posted with its lead news story; threshold ignored; a country whose list is over 3 hours old is left out). **Preview:** with no healthy account at all the queue is still built (items have `preview: true`, no sends; `autopilot.preview` is true), so nothing is posted and previews never count as duplicates. Code: `app/modules/distribution/queue.py`.

## Social distribution · Article distribution (`/api/v1/distribution/articles`)
Backs `/dashboard/distribution/articles`. Key scope `distribution:articles` + `X-Admin-Session`.

| Method | Path | body / query | returns |
|---|---|---|---|
| `GET` | `` | `country` (ISO code) `category` `status` `q` `limit` `offset` | `items[]` (article, `status`, `excluded`, `accounts[]` with each account's latest send, `available`), `counts`, `filters`, `synced_at` |
| `POST` | `/share` | `article_ids[]` (≤50), `account_ids[]` (omit = every healthy account), `at` (omit = now; future ISO time with timezone = schedule) | per article: `queued[]` (with result when sent now), `skipped[]` with reason |
| `POST` | `/exclude` | `article_ids[]`, `excluded` | `updated`, `not_found`, `cancelled` (scheduled sends cancelled) |
| `GET` | `/{id}/preview` | | per account: exact `text`, `length`/`limit`, tracking `link`, `can_send` + `reason` |

`status`: `not_shared`, `scheduled`, `partly_shared`, `published` (every healthy account that can take it has it), `failed`, `excluded`. The list reads the published `seo_articles` directly (no copy to sync). An article is never sent twice to the same account (shared or scheduled accounts are skipped; failed ones can be retried). Hand shares go out even while the autopilot is paused, and autopilot rebuilds never touch them. Excluded articles are skipped by Share now and the autopilot. Code: `app/modules/distribution/articles.py`.

## Social distribution · Calendar (`/api/v1/distribution/calendar`)
Backs `/dashboard/distribution/calendar`. Same posts as the queue over time, so the same scope: `distribution:queue` + `X-Admin-Session`.

| Method | Path | body / query | returns |
|---|---|---|---|
| `GET` | `` | `start` `end` (YYYY-MM-DD, ≤62 days) `tz` (IANA, default UTC) `platform` | `posts[]` (one per account: `at`, local `day`, `platform`, `account_name`, `status`, `source` autopilot/manual, `keyword`, `article`, `post_url`, `error`, `movable`), `days[]` (counts per day), `totals`, `today` |
| `PATCH` | `/posts/{id}` | `date` (keeps the local time of day; drag to another day) **or** `at` (exact time with timezone), `tz` | `{status, post}`; 409 published/failed/going out, 422 past |
| `DELETE` | `/posts/{id}` | | cancels a post that has not gone out (409 otherwise) |

`status`: `published`, `scheduled`, `held` (autopilot post due while paused), `sending`, `failed`, `missed`; cancelled posts are not shown. Moving an autopilot post makes it hand-scheduled: the hourly rebuild no longer moves or drops it, and like other hand shares it goes out even while the autopilot is paused. Autopilot posts exist only for the hours the queue has built (3 ahead by default), so later days show hand-scheduled posts only. Code: `app/modules/distribution/calendar.py`.

## Visitor behaviour (`/api/v1/behaviour/*`)

How each anonymous visitor behaves and what they like. The website has no reader accounts, so a "user" is a random id
(16-64 characters) that the website makes for a browser. Only the website's server calls this.

| Call | Scope | Does |
|---|---|---|
| `POST /events` | `behaviour:write` | `{"events": [{"visitor_id", "type", "key", ...}]}`, up to 50 |
| `GET /visitors` | `behaviour:read` | visitors, most recently active first |
| `GET /visitors/{id}` | `behaviour:read` | `behaviour` (loyalty, visits, read time, busiest hours) and `likes` (categories, countries, topics, tags, searches) |
| `DELETE /visitors/{id}` | `behaviour:read` | erase that visitor |

Event types: `view`, `read` (with `seconds`), `click`, `share` (these need `key`) and `search` (needs `query`).
Category, tags, country and topic are filled in from the published article behind `key`; send `category`/`country` for
other pages. Newer and stronger actions weigh more. No IP address is stored, email addresses and long numbers are removed
from searches, and events are deleted after `BEHAVIOUR_RETENTION_DAYS` (90).

Keys: `python -m scripts.create_key web-behaviour behaviour:write` and `python -m scripts.create_key analyst behaviour:read`.

## Social posts (Claude)
See the website repo, `docs/social-posts.md`: routes under `/api/v1/distribution/social-posts`, job run by the scheduler, `python -m scripts.social_generate <id> --dry-run`.

## Deploying
Keep the production settings in `.env.deploy` on your computer (git-ignored): the variables from `.env.example`, plus
`API_SERVER=user@host` and `API_DIR=/path/to/the/api/folder`. Start from your working `.env` (`cp .env .env.deploy`).
`./deploy.sh` checks it (`python3 scripts/check_env.py`), copies the code and the file to the server (`.env` there is
replaced; the old one is kept as `.env.bak`), rebuilds the image and replaces the container.
On the server itself (no `.env.deploy`), `./deploy.sh` rebuilds and restarts with the `.env` there.
