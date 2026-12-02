import math
import re
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query

from app.core.database import KEYWORDS, RESEARCH_REPORTS, SEO_ARTICLES, SEO_REVISIONS, get_db, utcnow
from app.modules.auth.dependencies import rate_limited_scope
from app.modules.auth.schemas import Principal
from app.modules.collector.service import spawn
from app.modules.seo import generation, publishing
from app.modules.seo.schemas import ArticleUpdate, GenerateRequest, PublishRequest, RegenerateRequest, StatusRequest
from app.modules.seo.services import ContentQualityService, ContentResearchService, NoKeywords

router = APIRouter(prefix="/api/v1/seo", tags=["seo"])
read, generate_scope, write, review, publish_scope = (rate_limited_scope(s) for s in ("seo:read", "seo:generate", "seo:write", "seo:review", "seo:publish"))
HEX = r"^[a-f0-9]{24}$"


async def load(db, aid: str) -> Dict[str, Any]:
    d = await db[SEO_ARTICLES].find_one({"_id": aid})
    if not d:
        raise HTTPException(404, "Article not found")
    return d


@router.post("/generate", status_code=202)
async def generate(body: GenerateRequest, who: Principal = Depends(generate_scope), db=Depends(get_db)):
    """Create an article from a COMPLETED research report + its keyword research. Runs in the background: poll GET /seo/{id}."""
    rep = await db[RESEARCH_REPORTS].find_one({"_id": body.research_id})
    if not rep:
        raise HTTPException(404, "Research report not found")
    if rep["status"] != "completed":
        raise HTTPException(409, f"Articles can only be generated from a completed research report (this one is {rep['status']}).")
    try:
        kw = await ContentResearchService.keyword_set(db, body.research_id, body.geo, body.language, body.primary_keyword_id, body.secondary_keyword_ids)
    except NoKeywords as e:
        raise HTTPException(409, str(e))
    aid = await generation.create_article(db, rep, kw, who.name, body.instructions)
    spawn(generation.run_generation(db, aid))
    return {"id": aid, "status": "draft", "generation": "queued"}


@router.get("")
async def list_articles(status: Optional[str] = Query(None, pattern="^(draft|pending_review|approved|rejected|published)$"), category: Optional[str] = Query(None, max_length=40),
                        geo: Optional[str] = Query(None, pattern=r"^[A-Za-z]{2}$"), research_id: Optional[str] = Query(None, pattern=HEX), q: Optional[str] = Query(None, max_length=100),
                        page: int = Query(1, ge=1, le=10000), page_size: int = Query(20, ge=1, le=100), _: Principal = Depends(read), db=Depends(get_db)):
    f: Dict[str, Any] = {}
    if status:
        f["status"] = status
    if category:
        f["content.category_slug"] = category
    if geo:
        f["geo"] = geo.upper()
    if research_id:
        f["research_id"] = research_id
    if q:
        f["content.headline"] = {"$regex": re.escape(q), "$options": "i"}
    total = await db[SEO_ARTICLES].count_documents(f)
    docs = await db[SEO_ARTICLES].find(f).sort([("updated_at", -1), ("_id", 1)]).skip((page - 1) * page_size).limit(page_size).to_list(length=page_size)
    items = []
    for d in docs:
        c = d.get("content") or {}
        items.append(generation.iso({"id": d["_id"], "headline": c.get("headline"), "slug": d["slug"], "status": d["status"], "category": c.get("category"), "geo": d["geo"], "language": d["language"],
                                     "primary_keyword": c.get("primary_keyword"), "word_count": c.get("word_count"), "quality_score": (d.get("quality") or {}).get("score"),
                                     "generation_state": (d.get("generation") or {}).get("state"), "publication_state": d["publication"]["state"], "revision": d["revision"],
                                     "updated_at": d["updated_at"], "research_id": d["research_id"]}))
    return {"items": items, "total": total, "page": page, "page_size": page_size, "pages": max(1, math.ceil(total / page_size))}


@router.get("/{aid}")
async def get_article(aid: str = Path(..., pattern=HEX), _: Principal = Depends(read), db=Depends(get_db)):
    d = await load(db, aid)
    out = generation.internal_view(d)
    if d.get("content"):
        from app.modules.seo.services import HeadingGenerationService
        out["outline"] = HeadingGenerationService.outline(d["content"])
    kw = await db[KEYWORDS].find({"research_id": d["research_id"], "geo": d["geo"], "language": d["language"]}).sort("relevance", -1).limit(60).to_list(length=60)
    out["keyword_options"] = [{"id": k["_id"], "keyword": k["keyword"], "classification": k["classification"], "selection": k.get("selection"), "google_metrics": bool(k.get("metrics")),
                               "avg_monthly_searches": (k.get("metrics") or {}).get("avg_monthly_searches")} for k in kw]
    return out


@router.put("/{aid}")
async def update_article(body: ArticleUpdate, aid: str = Path(..., pattern=HEX), who: Principal = Depends(write), db=Depends(get_db)):
    """Save edits. Creates a revision. Any edit sends the article back to draft: changed content must be re-reviewed."""
    art = await load(db, aid)
    if await generation.is_generating(db, art):
        raise HTTPException(409, "The article is being generated. Wait for it to finish.")
    return generation.internal_view(await generation.apply_update(db, art, body, who.name))


@router.post("/{aid}/regenerate", status_code=202)
async def regenerate(body: Optional[RegenerateRequest] = None, aid: str = Path(..., pattern=HEX), who: Principal = Depends(generate_scope), db=Depends(get_db)):
    """Re-run generation. The current text is kept as a revision; the URL slug is never changed."""
    body = body or RegenerateRequest()
    art = await load(db, aid)
    if await generation.is_generating(db, art):
        raise HTTPException(409, "The article is already being generated.")
    upd: Dict[str, Any] = {"generation.state": "queued", "generation.error": None, "generation.attempt": (art["generation"].get("attempt", 1) + 1), "generation.instructions": body.instructions,
                           "updated_at": utcnow()}
    if body.primary_keyword_id or body.secondary_keyword_ids is not None:
        try:
            kw = await ContentResearchService.keyword_set(db, art["research_id"], art["geo"], art["language"], body.primary_keyword_id or art["keyword_ids"]["primary"],
                                                          body.secondary_keyword_ids if body.secondary_keyword_ids is not None else art["keyword_ids"]["secondary"])
        except NoKeywords as e:
            raise HTTPException(409, str(e))
        upd["keyword_ids"] = {"primary": kw["primary"]["_id"], "secondary": [d["_id"] for d in kw["secondary"]]}
    await db[SEO_ARTICLES].update_one({"_id": aid}, {"$set": upd})
    spawn(generation.run_generation(db, aid))
    return {"id": aid, "generation": "queued", "attempt": upd["generation.attempt"]}


@router.post("/{aid}/quality-check")
async def quality_check(aid: str = Path(..., pattern=HEX), _: Principal = Depends(write), db=Depends(get_db)):
    art = await load(db, aid)
    if not art.get("content"):
        raise HTTPException(409, "This article has no content yet.")
    q = await ContentQualityService.run(db, art["content"])
    q["revision"] = art["revision"]
    await db[SEO_ARTICLES].update_one({"_id": aid}, {"$set": {"quality": q}})
    return generation.iso(q)


@router.post("/{aid}/status")
async def set_status(body: StatusRequest, aid: str = Path(..., pattern=HEX), who: Principal = Depends(write), db=Depends(get_db)):
    """draft -> pending_review (editor). pending_review -> approved | rejected needs the separate `seo:review` scope."""
    if body.status in ("approved", "rejected") and "seo:review" not in who.scopes:
        raise HTTPException(403, "Approving or rejecting needs the seo:review scope.")
    art = await load(db, aid)
    return generation.internal_view(await generation.transition(db, art, body.status, body.note, who.name))


@router.post("/{aid}/publish")
async def publish(body: Optional[PublishRequest] = None, aid: str = Path(..., pattern=HEX), who: Principal = Depends(publish_scope), db=Depends(get_db)):
    """Publish now, or schedule with `publish_at`. Also pushes an approved update of an already-published article live."""
    body = body or PublishRequest()
    return generation.internal_view(await publishing.publish(db, await load(db, aid), body.publish_at, body.breaking))


@router.post("/{aid}/unpublish")
async def unpublish(aid: str = Path(..., pattern=HEX), who: Principal = Depends(publish_scope), db=Depends(get_db)):
    return generation.internal_view(await publishing.unpublish(db, await load(db, aid)))


@router.get("/{aid}/revisions")
async def revisions(aid: str = Path(..., pattern=HEX), _: Principal = Depends(read), db=Depends(get_db)):
    await load(db, aid)
    docs = await db[SEO_REVISIONS].find({"article_id": aid}).sort("rev", -1).limit(100).to_list(length=100)
    return {"items": [generation.iso({"rev": r["rev"], "reason": r["reason"], "saved_by": r["saved_by"], "saved_at": r["saved_at"], "headline": r["content"].get("headline"), "word_count": r["content"].get("word_count")}) for r in docs]}


@router.get("/{aid}/revisions/{rev}")
async def get_revision(aid: str = Path(..., pattern=HEX), rev: int = Path(..., ge=1), _: Principal = Depends(read), db=Depends(get_db)):
    r = await db[SEO_REVISIONS].find_one({"article_id": aid, "rev": rev})
    if not r:
        raise HTTPException(404, "Revision not found")
    return generation.iso({"rev": rev, "reason": r["reason"], "saved_by": r["saved_by"], "saved_at": r["saved_at"], "content": r["content"]})


@router.post("/{aid}/revisions/{rev}/restore")
async def restore(aid: str = Path(..., pattern=HEX), rev: int = Path(..., ge=1), who: Principal = Depends(write), db=Depends(get_db)):
    """Copy an old revision into the working copy as a NEW revision (history is never rewritten). Sends the article back to draft."""
    art = await load(db, aid)
    r = await db[SEO_REVISIONS].find_one({"article_id": aid, "rev": rev})
    if not r:
        raise HTTPException(404, "Revision not found")
    new = art["revision"] + 1
    content = {**r["content"]}
    clash = await db[SEO_ARTICLES].find_one({"slug": content["slug"], "_id": {"$ne": aid}}, {"_id": 1})
    if clash:
        content["slug"] = art["slug"]
    await generation.save_revision(db, aid, new, content, f"restore of revision {rev}", who.name)
    await db[SEO_ARTICLES].update_one({"_id": aid}, {"$set": {"content": content, "slug": content["slug"], "revision": new, "status": "draft", "review": None, "updated_at": utcnow()}})
    return generation.internal_view(await db[SEO_ARTICLES].find_one({"_id": aid}))
