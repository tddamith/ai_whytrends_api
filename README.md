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
- **Every headline is saved.** The collector writes each news item of each trending topic to `headline_articles` (one doc per URL, `_id` = first 24 hex of sha1(url), the same id the website puts in `/news/{slug}-{id}`). Nothing is deleted unless `HEADLINE_KEEP_DAYS` > 0 (default 365; 0 = forever). `GET /api/public/v1/headlines/{id}` returns one, so a story page still opens after it leaves the live feed.
- **Every `SEO_REFRESH_MINUTES` (default 30) the worker** (`python -m app.worker`, or `ENABLE_SCHEDULER=true`) runs `modules/seo/auto.py`: rebuilds `trend_keywords` from the stored topics (merged across countries, `active` while seen in the last `KEYWORD_ACTIVE_HOURS`), prunes old headlines, then POSTs `WEB_REVALIDATE_URL` with `x-revalidate-secret: WEB_REVALIDATE_SECRET` so the website rebuilds its sitemap and trend pages. Result and time are stored in `scheduler_state` (`_id: seo_refresh`). Safe with several workers (Redis lock).
- `GET /api/public/v1/seo/keywords?limit=&country=` lists the active keywords. Traffic is Google Trends' lower-bound bucket, **not** search volume (that needs Google Ads, see Phase 4).
- Needs the worker running continuously in production. `ENABLE_SCHEDULER` is false by default.

## Batch articles: `python -m scripts.batch_articles`
Creates many original articles through the normal pipeline (research -> keywords -> AI draft -> quality check, optionally approve + scheduled publish), using the HTTP API so every scope and the quality gate still apply. Needs the API running and `PUBLISH_API_KEY` (env var or `../ai_whytrends_web/.env.local`) with `trends:read research:run keywords:research seo:generate seo:write seo:review seo:publish`.
- No flags: dry run, lists the topics it would use (most-searched, 2+ news items, spread over categories, sensitive and vague topics skipped).
- `--run --count N`: writes drafts and leaves them `pending_review` for an editor.
- `--run --publish --per-day 3`: also approves articles that pass the check (400+ words) and schedules them, 3 a day. Failing ones stay drafts.
- Results are written to `scripts/batch_report.json`. Start small: `--run --count 3`, read the drafts, then scale up.
