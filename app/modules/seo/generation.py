"""Article lifecycle: create -> generate -> edit (revisions) -> quality check -> status transitions."""
import copy
import logging
import secrets
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

from fastapi import HTTPException

from app.core.config import get_settings
from app.core.database import RESEARCH_REPORTS, SEO_ARTICLES, SEO_REVISIONS, utcnow
from app.core.redis import acquire_lock, release_lock
from app.modules.research.llm import AIError
from app.modules.seo import llm as seollm
from app.modules.seo.sanitize import clean_html, plain
from app.modules.seo.schemas import ArticleUpdate, CATEGORIES
from app.modules.seo.services import (ContentQualityService, ContentResearchService, HeadingGenerationService, MetadataGenerationService, NotEnoughFacts,
                                      NoKeywords, SEOContentService, category_slug)

log = logging.getLogger(__name__)
TRANSITIONS = {"draft": {"pending_review"}, "pending_review": {"draft", "approved", "rejected"}, "approved": {"pending_review"}, "rejected": {"draft"}, "published": {"pending_review"}}


def new_id() -> str:
    return secrets.token_hex(12)


def iso(v: Any) -> Any:
    if isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, dict):
        return {k: iso(x) for k, x in v.items()}
    if isinstance(v, list):
        return [iso(x) for x in v]
    return v


def internal_view(d: Dict[str, Any]) -> Dict[str, Any]:
    """Editor view. `live` (the public snapshot) is summarised, never inlined."""
    out = {("id" if k == "_id" else k): v for k, v in d.items() if k != "live"}
    live = d.get("live")
    out["live_summary"] = {"slug": live["slug"], "revision": live["revision"], "published_at": live["published_at"], "updated_at": live["updated_at"]} if live else None
    out["has_unpublished_changes"] = bool(live and live["revision"] != d.get("revision"))
    return iso(out)


async def create_article(db, report: Dict[str, Any], kw: Dict[str, Any], who: str, instructions: Optional[str]) -> str:
    aid, now = new_id(), utcnow()
    await db[SEO_ARTICLES].insert_one({
        "_id": aid, "research_id": report["_id"], "trend_id": report["trend_id"], "geo": kw["geo"], "language": kw["language"], "slug": f"pending-{aid}",
        "keyword_ids": {"primary": kw["primary"]["_id"], "secondary": [d["_id"] for d in kw["secondary"]]}, "status": "draft", "content": None, "revision": 0,
        "generation": {"state": "queued", "attempt": 1, "mode": None, "model": None, "warnings": [], "error": None, "instructions": instructions},
        "quality": None, "author": {"name": get_settings().editorial_author_name}, "review": None,
        "publication": {"state": "unpublished", "scheduled_at": None, "published_at": None, "first_published_at": None, "unpublished_at": None, "breaking": False},
        "live": None, "created_by": who, "created_at": now, "updated_at": now})
    return aid


async def save_revision(db, art_id: str, rev: int, content: Dict[str, Any], reason: str, who: str) -> None:
    await db[SEO_REVISIONS].update_one({"article_id": art_id, "rev": rev}, {"$set": {"article_id": art_id, "rev": rev, "content": content, "reason": reason, "saved_by": who, "saved_at": utcnow()}}, upsert=True)


async def is_generating(db, art: Dict[str, Any], minutes: int = 10) -> bool:
    g = art.get("generation") or {}
    return g.get("state") in ("queued", "running") and art["updated_at"].replace(tzinfo=None) >= (utcnow() - timedelta(minutes=minutes)).replace(tzinfo=None)


async def run_generation(db, aid: str) -> None:
    art = await db[SEO_ARTICLES].find_one({"_id": aid})
    if not art:
        return
    token = await acquire_lock(f"seo:{aid}", 600)
    if token is None:
        return
    try:
        await _generate(db, art)
    except Exception:  # noqa: BLE001
        log.exception("seo generation crashed for %s", aid)
        await _fail(db, aid, "Internal error while generating this article. See server logs.")
    finally:
        await release_lock(f"seo:{aid}", token)


async def _fail(db, aid: str, msg: str) -> None:
    await db[SEO_ARTICLES].update_one({"_id": aid}, {"$set": {"generation.state": "failed", "generation.error": msg, "updated_at": utcnow()}})


async def _generate(db, art: Dict[str, Any]) -> None:
    aid = art["_id"]
    await db[SEO_ARTICLES].update_one({"_id": aid}, {"$set": {"generation.state": "running", "generation.error": None, "updated_at": utcnow()}})
    report = await db[RESEARCH_REPORTS].find_one({"_id": art["research_id"]})
    if not report or report["status"] != "completed":
        return await _fail(db, aid, "The research report is no longer completed.")
    try:
        kw = await ContentResearchService.keyword_set(db, art["research_id"], art["geo"], art["language"], art["keyword_ids"]["primary"], art["keyword_ids"]["secondary"])
        pack = ContentResearchService.build_pack(report, kw)
    except (NoKeywords, NotEnoughFacts) as e:
        return await _fail(db, aid, str(e))
    svc = SEOContentService(seollm.get_seo_llm())
    try:
        content, meta = await svc.write(db, pack, kw, (art.get("generation") or {}).get("instructions"), aid)
    except AIError as e:
        return await _fail(db, aid, f"ai_error: {str(e)[:200]}")
    if art.get("content"):
        content["slug"] = art["content"]["slug"]            # regenerating must not move an existing URL
        content["featured_image"] = art["content"].get("featured_image")
    rev = art["revision"] + 1
    content["quality_ref"] = rev
    quality = await ContentQualityService.run(db, content)
    await save_revision(db, aid, rev, content, "generate" if rev == 1 else "regenerate", art.get("created_by", "system"))
    await db[SEO_ARTICLES].update_one({"_id": aid}, {"$set": {
        "content": content, "slug": content["slug"], "revision": rev, "status": "draft", "quality": {**quality, "revision": rev}, "updated_at": utcnow(),
        "generation.state": "done", "generation.mode": meta["mode"], "generation.model": meta["model"], "generation.warnings": meta["warnings"], "generation.error": None,
        "generation.prompt_version": seollm.PROMPT_VERSION, "generation.generated_at": utcnow()}})


async def apply_update(db, art: Dict[str, Any], body: ArticleUpdate, who: str) -> Dict[str, Any]:
    if not art.get("content"):
        raise HTTPException(409, "This article has no content yet (generation not finished).")
    if body.expected_revision != art["revision"]:
        raise HTTPException(409, {"message": "The article changed since you opened it. Reload and re-apply your edits.", "current_revision": art["revision"]})
    c = copy.deepcopy(art["content"])
    d = body.model_dump(exclude_unset=True)
    d.pop("expected_revision", None)
    for k in ("headline", "seo_title", "meta_description", "h1", "excerpt", "primary_keyword"):
        if k in d and d[k] is not None:
            c[k] = plain(d[k], 400)
    if d.get("secondary_keywords") is not None:
        c["secondary_keywords"] = [plain(x, 100) for x in d["secondary_keywords"] if plain(x, 100)][:10]
    if d.get("tags") is not None:
        c["tags"] = d["tags"]
    if d.get("search_intent"):
        c["search_intent"] = d["search_intent"]
    if d.get("category"):
        c["category"] = d["category"]
    if d.get("intro_html") is not None:
        c["intro_html"] = clean_html(d["intro_html"])
    if d.get("sections") is not None:
        c["sections"] = HeadingGenerationService.normalize(d["sections"], {f["id"] for f in c.get("facts", [])})
    if d.get("faqs") is not None:
        c["faqs"] = [{"question": plain(f["question"], 200), "answer_html": clean_html(f["answer_html"])} for f in d["faqs"] if plain(f["question"], 200) and clean_html(f["answer_html"])]
    if d.get("image_brief") is not None:
        c["image_brief"] = {k: plain(v, 600) for k, v in d["image_brief"].items()}
    if "featured_image" in d:
        fi = d["featured_image"]
        if fi:
            u = urlsplit(fi["url"])
            hosts = [h.lower() for h in get_settings().featured_image_hosts]
            if u.scheme != "https" or not u.hostname or u.hostname.lower() not in hosts:
                raise HTTPException(422, "Featured images must be https URLs on an allowed host (FEATURED_IMAGE_HOSTS).")
            c["featured_image"] = {"url": fi["url"], "alt": plain(fi["alt"], 200)}
        else:
            c["featured_image"] = None
    if d.get("slug") is not None:
        slug = MetadataGenerationService.slugify(d["slug"])
        if slug != await MetadataGenerationService.unique_slug(db, slug, art["_id"]):
            raise HTTPException(409, f"The slug '{slug}' is already used by another article.")
        c["slug"] = slug
    c = MetadataGenerationService.finalize(c)
    c["slug"] = c.get("slug") or art["slug"]
    c = SEOContentService.finish(c)
    rev = art["revision"] + 1
    await save_revision(db, art["_id"], rev, c, "edit", who)
    status = "draft" if art["status"] != "draft" else "draft"      # any edit invalidates review/approval: content must be re-reviewed
    await db[SEO_ARTICLES].update_one({"_id": art["_id"]}, {"$set": {"content": c, "slug": c["slug"], "revision": rev, "status": status, "review": None, "updated_at": utcnow()}})
    return await db[SEO_ARTICLES].find_one({"_id": art["_id"]})


async def transition(db, art: Dict[str, Any], status: str, note: Optional[str], who: str) -> Dict[str, Any]:
    if status not in TRANSITIONS.get(art["status"], set()):
        raise HTTPException(409, f"Cannot move an article from {art['status']} to {status}.")
    if not art.get("content"):
        raise HTTPException(409, "This article has no content yet.")
    if status == "approved":
        q = art.get("quality")
        if not q or q.get("revision") != art["revision"]:
            raise HTTPException(409, "Run the quality check on the current revision before approving.")
        if not q["passed"]:
            raise HTTPException(409, f"The quality check has {q['fails']} failing item(s). Fix them or edit the article first.")
    review = {"status": status, "by": who, "at": utcnow(), "note": note} if status in ("approved", "rejected") else None
    await db[SEO_ARTICLES].update_one({"_id": art["_id"]}, {"$set": {"status": status, "review": review, "updated_at": utcnow()}})
    return await db[SEO_ARTICLES].find_one({"_id": art["_id"]})
