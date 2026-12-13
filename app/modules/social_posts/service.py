"""Social posts: one document per article (`social_posts`, _id = the article's id), which is also the job queue.
An "article" is a published CMS article or a trending headline page. Status: pending -> generating -> ready | failed -> posted."""
import logging
import secrets
from datetime import timedelta
from typing import Any, Dict, List, Optional

from pymongo import ReturnDocument

from app.core.config import get_settings
from app.core.database import AI_USAGE, DIST_QUEUE, DIST_SENDS, HEADLINES, SEO_ARTICLES, SOCIAL_POSTS, TOPICS, aware, utcnow
from app.modules.distribution import queue
from app.modules.distribution.providers import PlatformError, Revoked
from app.modules.distribution import service as accounts
from app.modules.social_posts import card, claude, facebook
from app.modules.social_posts.parsing import clean_caption, hashtags

log = logging.getLogger(__name__)
MANUAL_PER_HOUR = 10
STALE_AFTER = timedelta(minutes=10)     # a "generating" job older than this was interrupted: take it again


class SocialError(Exception):
    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


# ------------------------------------------------------------------ the article behind a post

def _strip(html: str) -> str:
    import re
    return " ".join(re.sub(r"<[^>]+>", " ", html or "").split())


async def load_article(db, article_id: str) -> Optional[Dict[str, Any]]:
    base = get_settings().distribution_site_url.rstrip("/")
    d = await db[SEO_ARTICLES].find_one({"_id": article_id})
    if d is not None:
        live = d.get("live") if (d.get("publication") or {}).get("state") == "published" else None
        c = (live or {}).get("content") or d.get("content")
        if not c:
            return None
        slug = (live or {}).get("slug") or d["slug"]
        return {"id": d["_id"], "kind": "article", "published": live is not None, "title": c["headline"], "slug": slug, "url": f"{base}/news/{slug}",
                "excerpt": c.get("excerpt") or _strip(c.get("body_html", ""))[:1500], "category": c.get("category"), "keyword": c.get("primary_keyword"),
                "image": (c.get("featured_image") or {}).get("url")}
    h = await db[HEADLINES].find_one({"_id": article_id})
    if h is None:
        return None
    topic = await db[TOPICS].find_one({"_id": h.get("topic_id")}) or h.get("trend") or {}
    slug = queue.headline_slug(h["_id"], h["title"])
    return {"id": h["_id"], "kind": "headline", "published": True, "title": h["title"], "slug": slug, "url": f"{base}/news/{slug}",
            "excerpt": h.get("excerpt") or "", "category": h.get("category"), "keyword": h.get("keyword") or topic.get("keyword"), "image": h.get("image") or topic.get("image")}


# ------------------------------------------------------------------ records

def view(d: Optional[dict]) -> Optional[dict]:
    if d is None:
        return None
    when = lambda v: aware(v) if v else None          # noqa: E731
    return {"article_id": d["_id"], "kind": d.get("kind"), "title": d.get("title"), "url": d.get("url"), "status": d["ai_status"], "error": d.get("ai_error"),
            "warning": d.get("warning"), "caption": d.get("social_caption"), "hashtags": d.get("social_hashtags") or [], "card_url": d.get("og_card_url"), "post_card_url": d.get("post_card_url"),
            "card_headline": d.get("card_headline"), "image_prompt": d.get("image_prompt"), "model": d.get("ai_model"),
            "input_tokens": d.get("ai_input_tokens"), "output_tokens": d.get("ai_output_tokens"), "fb_post_id": d.get("fb_post_id"), "fb_post_url": d.get("fb_post_url"),
            "fb_uncertain": bool(d.get("fb_uncertain")), "generated_at": when(d.get("generated_at")), "posted_at": when(d.get("posted_at"))}


async def get(db, article_id: str) -> Optional[dict]:
    return await db[SOCIAL_POSTS].find_one({"_id": article_id})


async def log_usage(db, article_id: str, calls: List[dict]) -> None:
    now = utcnow()
    for c in calls:
        await db[AI_USAGE].insert_one({"_id": secrets.token_hex(12), "at": now, "day": now.strftime("%Y-%m-%d"), "feature": "social_post", "article_id": article_id, **c})


async def usage_by_day(db, days: int = 30) -> List[dict]:
    since = utcnow() - timedelta(days=days)
    out: Dict[str, dict] = {}
    for u in await db[AI_USAGE].find({"at": {"$gte": since}}).to_list(length=100000):
        row = out.setdefault(u["day"], {"day": u["day"], "calls": 0, "input_tokens": 0, "output_tokens": 0})
        row["calls"] += 1
        row["input_tokens"] += u.get("input_tokens") or 0
        row["output_tokens"] += u.get("output_tokens") or 0
    return sorted(out.values(), key=lambda r: r["day"], reverse=True)


# ------------------------------------------------------------------ generating

async def enqueue(db, article_id: str, trigger: str = "publish", instructions: str = "") -> bool:
    """Queues a job for the scheduler. On publish: only for an article that never had one (an update is not a new post)."""
    article = await load_article(db, article_id)
    if article is None:
        return False
    if trigger == "publish" and await get(db, article_id):
        return False
    now = utcnow()
    await db[SOCIAL_POSTS].update_one({"_id": article_id}, {
        "$set": {"kind": article["kind"], "title": article["title"], "url": article["url"], "ai_status": "pending", "ai_error": None,
                 "trigger": trigger, "instructions": instructions, "queued_at": now},
        "$setOnInsert": {"created_at": now}}, upsert=True)
    return True


async def on_publish(db, article_id: str) -> None:
    """Called by publishing. Never raises: a social post must not break publishing."""
    if not claude.configured():
        return
    try:
        await enqueue(db, article_id, "publish")
    except Exception:  # noqa: BLE001
        log.exception("could not queue the social post for %s", article_id)


async def allow_manual(db, article_id: str) -> None:
    """At most MANUAL_PER_HOUR hand-started generations per article."""
    now = utcnow()
    d = await get(db, article_id) or {}
    recent = [t for t in d.get("manual_runs", []) if aware(t) > now - timedelta(hours=1)]
    if len(recent) >= MANUAL_PER_HOUR:
        raise SocialError(f"This article was regenerated {MANUAL_PER_HOUR} times in the last hour. Try again later.", 429)
    await db[SOCIAL_POSTS].update_one({"_id": article_id}, {"$set": {"manual_runs": recent + [now]}})


async def request_generate(db, article_id: str, instructions: str = "") -> None:
    if not claude.configured():
        raise SocialError("ANTHROPIC_API_KEY is not set in the API.")
    d = await get(db, article_id)
    if d and d["ai_status"] in ("pending", "generating") and aware(d.get("queued_at")) > utcnow() - STALE_AFTER:
        raise SocialError("This post is already being written.")
    if not await enqueue(db, article_id, "manual", instructions):
        raise SocialError("Article not found.", 404)
    await allow_manual(db, article_id)


async def claim(db, article_id: Optional[str] = None) -> Optional[dict]:
    now = utcnow()
    due: Dict[str, Any] = {"$or": [{"ai_status": "pending"}, {"ai_status": "generating", "started_at": {"$lt": now - STALE_AFTER}}]}
    if article_id:
        due["_id"] = article_id
    return await db[SOCIAL_POSTS].find_one_and_update(due, {"$set": {"ai_status": "generating", "started_at": now}},
                                                      sort=[("queued_at", 1)], return_document=ReturnDocument.AFTER)


async def process(db, job: dict) -> None:
    """One claimed job: text, card, save, refresh the page, tell Facebook, and (publish jobs, AUTO_POST_FACEBOOK) post."""
    aid = job["_id"]

    async def fail(message: str) -> None:
        await db[SOCIAL_POSTS].update_one({"_id": aid}, {"$set": {"ai_status": "failed", "ai_error": message[:400]}})

    try:
        article = await load_article(db, aid)
        if article is None:
            return await fail("The article no longer exists.")
        try:
            made = await claude.generate_social_post(article, job.get("instructions") or "")
        except claude.ClaudeError as e:
            await log_usage(db, aid, e.calls)
            return await fail(str(e))
        await log_usage(db, aid, made["calls"])
        post = made["post"]
        fields = {"social_caption": post["caption"], "social_hashtags": post["hashtags"], "card_headline": post["card_headline"], "card_kicker": post["card_kicker"],
                  "image_prompt": post["image_prompt"], "ai_model": made["model"], "ai_input_tokens": sum(c["input_tokens"] for c in made["calls"]),
                  "ai_output_tokens": sum(c["output_tokens"] for c in made["calls"]), "title": article["title"], "url": article["url"]}
        await db[SOCIAL_POSTS].update_one({"_id": aid}, {"$set": fields})          # keep the text even if the image fails
        try:
            saved = await card.render(article, post)
        except card.CardError as e:
            return await fail(str(e))
        await db[SOCIAL_POSTS].update_one({"_id": aid}, {"$set": {"og_card_url": saved["url"], "post_card_url": saved.get("post_url"),
                                                                  "ai_status": "posted" if job.get("fb_post_id") else "ready",
                                                                  "ai_error": None, "warning": None, "generated_at": utcnow()}})
        if article["published"]:
            await announce(db, article)
            if job.get("trigger") == "publish" and article["kind"] == "article" and get_settings().auto_post_facebook:
                try:
                    await post_to_facebook(db, aid)
                except SocialError as e:
                    await db[SOCIAL_POSTS].update_one({"_id": aid}, {"$set": {"warning": f"Not posted automatically: {e}"[:400]}})
    except Exception:  # noqa: BLE001 - one bad job must not stop the queue
        log.exception("social post job failed for %s", aid)
        await fail("Something went wrong. The API log has the details.")


async def announce(db, article: dict) -> None:
    """Refresh the website's page (new og:image), then ask Facebook to read it again. Best effort."""
    from app.modules.seo.publishing import invalidate_trend_cache, notify_web
    await invalidate_trend_cache()
    await notify_web([article["slug"]])
    try:
        connected = await facebook.page(db)
        if connected:
            await facebook.scrape(article["url"], connected[1])
    except (PlatformError, Revoked) as e:
        log.warning("facebook re-scrape failed: %s", e)


async def run_one(db, article_id: str) -> None:
    job = await claim(db, article_id)
    if job:
        await process(db, job)


async def run_jobs(db, limit: int = 3) -> int:
    """Scheduler step."""
    done = 0
    while done < limit:
        job = await claim(db)
        if job is None:
            break
        await process(db, job)
        done += 1
    await redraw_missing(db)
    return done


async def redraw_missing(db, limit: int = 3) -> int:
    """Posts written before the 1080x1080 post image existed: draw it from the saved card text (no Claude call). One try each."""
    done = 0
    rows = await db[SOCIAL_POSTS].find({"card_headline": {"$ne": None}, "og_card_url": {"$ne": None}, "post_card_url": {"$exists": False},
                                        "fb_post_id": None, "post_card_tried": {"$ne": True}}).limit(limit).to_list(length=limit)
    for d in rows:
        await db[SOCIAL_POSTS].update_one({"_id": d["_id"]}, {"$set": {"post_card_tried": True}})
        article = await load_article(db, d["_id"])
        if article is None:
            continue
        try:
            saved = await card.render(article, {"card_headline": d["card_headline"], "card_kicker": d.get("card_kicker") or "", "image_prompt": d.get("image_prompt") or ""})
        except card.CardError as e:
            log.warning("could not draw the post image for %s: %s", d["_id"], e)
            continue
        if saved.get("post_url"):
            await db[SOCIAL_POSTS].update_one({"_id": d["_id"]}, {"$set": {"post_card_url": saved["post_url"], "og_card_url": saved["url"]}})
            done += 1
    return done


# ------------------------------------------------------------------ editing and posting

async def edit(db, article_id: str, caption: str, tags: List[str]) -> None:
    d = await get(db, article_id)
    if d is None or not d.get("social_caption"):
        raise SocialError("There is no caption to edit yet. Generate one first.", 404)
    if d.get("fb_post_id"):
        raise SocialError("Already posted to Facebook, so the caption can no longer change here.")
    text = clean_caption(caption)
    if not text:
        raise SocialError("The caption is empty.", 422)
    await db[SOCIAL_POSTS].update_one({"_id": article_id}, {"$set": {"social_caption": text[:2000], "social_hashtags": hashtags(tags), "edited_at": utcnow()}})


def message_of(d: dict) -> str:
    return "\n\n".join(x for x in (d.get("social_caption"), " ".join(d.get("social_hashtags") or [])) if x)


async def post_to_facebook(db, article_id: str, confirm_not_posted: bool = False) -> None:
    """Posts once. Refuses when this module or the publishing queue already put the article on the Page."""
    d = await get(db, article_id)
    if d is None or not d.get("social_caption"):
        raise SocialError("Generate the post first.", 404)
    if d.get("fb_post_id"):
        raise SocialError("This article is already on your Facebook Page.")
    article = await load_article(db, article_id)
    if article is None or not article["published"]:
        raise SocialError("Publish the article before posting it.")
    if await db[DIST_SENDS].find_one({"article_id": article_id, "platform": "facebook", "status": {"$in": ["sending", "published"]}}):
        raise SocialError("The publishing queue has already posted this article to your Page.")
    try:
        connected = await facebook.page(db)
    except PlatformError as e:
        raise SocialError(str(e))
    if connected is None:
        raise SocialError("No Facebook Page is connected. Add one under Social distribution, Connected accounts.")
    row, token = connected

    # one poster at a time; a post whose outcome is unknown stays locked until the admin says they checked the Page
    lock: Dict[str, Any] = {"_id": article_id, "fb_post_id": None, "fb_posting": {"$ne": True}}
    if confirm_not_posted:
        lock = {"_id": article_id, "fb_post_id": None, "$or": [{"fb_posting": {"$ne": True}}, {"fb_uncertain": True}]}
    if await db[SOCIAL_POSTS].find_one_and_update(lock, {"$set": {"fb_posting": True, "fb_uncertain": False}}) is None:
        raise SocialError("This post is already being sent, or an earlier try may have reached Facebook. Check your Page first.")
    now = utcnow()
    try:
        sent = await _send(row, token, d, article)
    except Revoked as e:
        await accounts.mark_revoked(db, row["_id"], str(e))
        await db[SOCIAL_POSTS].update_one({"_id": article_id}, {"$set": {"fb_posting": False}})
        raise SocialError("Facebook access was withdrawn. Reconnect the Page under Connected accounts.")
    except PlatformError as e:
        unsure = str(e).startswith("could not reach")
        await db[SOCIAL_POSTS].update_one({"_id": article_id}, {"$set": {"fb_posting": unsure, "fb_uncertain": unsure, "warning": str(e)[:300]}})
        raise SocialError("Facebook didn’t answer, so the post may or may not be there. Check your Page before trying again." if unsure else f"Facebook refused the post: {e}")
    await db[SOCIAL_POSTS].update_one({"_id": article_id}, {"$set": {"fb_post_id": sent["id"], "fb_post_url": sent["url"], "fb_posting": False, "posted_at": now,
                                                                     "ai_status": "posted", "warning": None}})
    await _record_send(db, article, row, sent, now)


async def _send(row: dict, token: str, d: dict, article: dict) -> Dict[str, str]:
    """The post image as a photo, with the article link in the caption; a link post when there is no post image, or Facebook
    refuses the picture. A network error is never retried here: the photo may have been posted."""
    if d.get("post_card_url"):
        try:
            return await facebook.post_photo(row, token, f"{message_of(d)}\n\n👉 {article['url']}", d["post_card_url"])
        except PlatformError as e:
            if str(e).startswith("could not reach"):
                raise
            log.warning("facebook refused the post image for %s, posting the link: %s", article["id"], e)
    return await facebook.post_link(row, token, message_of(d), article["url"])


async def _record_send(db, article: dict, account: dict, sent: dict, now) -> None:
    """Writes the post into the distribution history, so the publishing queue never posts the same article again."""
    await db[DIST_SENDS].delete_many({"article_id": article["id"], "platform": "facebook", "status": "queued"})
    item_id = secrets.token_hex(8)
    await db[DIST_QUEUE].insert_one({"_id": item_id, "source": "manual", "slot_at": now, "keyword_id": None, "keyword": None, "started": True, "created_at": now,
                                     "article": {"id": article["id"], "slug": article["slug"], "headline": article["title"], "image_url": article.get("image")}})
    await db[DIST_SENDS].insert_one({"_id": secrets.token_hex(8), "item_id": item_id, "article_id": article["id"], "account_id": account["_id"], "platform": "facebook",
                                     "account_name": account["name"], "at": now, "status": "published", "url": article["url"], "source": "manual",
                                     "post_id": sent["id"], "post_url": sent["url"], "finished_at": now})
