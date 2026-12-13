"""Social distribution · Post creation. Same access rule as the queue: a key with `distribution:queue` plus the signed-in
admin's session. The page lists the queue's posts with what will be posted; every action returns the refreshed page."""
from datetime import timedelta
from typing import Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel, Field, field_validator

from app.core.config import get_settings
from app.core.database import DIST_CREATIONS, DIST_QUEUE, DIST_SENDS, aware, get_db
from app.modules.auth.dependencies import require_scope
from app.modules.distribution import creator, queue
from app.modules.distribution.providers import PROVIDERS
from app.modules.distribution.router import admin_session

router = APIRouter(prefix="/api/v1/distribution/creator", tags=["distribution"],
                   dependencies=[Depends(require_scope("distribution:queue")), Depends(admin_session)])
ITEM = Path(min_length=1, max_length=64)
Tone = Literal["calm", "friendly", "punchy"]


async def page_view(db) -> dict:
    data = await queue.queue_view(db)
    items = [i for h in data["hours"] for i in h["items"]]
    stored = {d["_id"]: d for d in await db[DIST_QUEUE].find({"_id": {"$in": [i["id"] for i in items]}}).to_list(length=500)}
    made = {d["_id"]: d for d in await db[DIST_CREATIONS].find({"_id": {"$in": [d["article"]["id"] for d in stored.values()]}}).to_list(length=500)}
    cfg = await creator.publish_settings(db)
    for row in items:
        item = stored[row["id"]]
        c = made.get(item["article"]["id"])
        row["article"]["id"] = item["article"]["id"]
        row["moved"] = bool(item.get("moved"))
        row["creation"] = None if c is None else {
            "captions": c.get("captions") or {}, "edited": c.get("edited") or [], "headline": c.get("headline"), "tag": c.get("tag") or "",
            "facts": c.get("facts") or [], "style": c.get("style") or "photo", "tone": c.get("tone") or "calm", "error": c.get("error"),
            "generated_at": aware(c["generated_at"]) if c.get("generated_at") else None,
            "version": int(aware(c["updated_at"]).timestamp()) if c.get("updated_at") else None}
        # one tab per platform that will post; with no account connected, show every platform as a preview
        connected = list(dict.fromkeys(s["platform"] for s in row["sends"]))
        platforms = [p for p in connected or list(PROVIDERS) if p in cfg["platforms"]] or connected or list(PROVIDERS)
        row["targets"] = list(dict.fromkeys(s["account_name"] for s in row["sends"] if s["platform"] in cfg["platforms"]))
        url = queue.article_url(item["article"]["slug"], "{platform}")
        row["posts"] = [{"platform": p, "name": PROVIDERS[p].name, "limit": PROVIDERS[p].limit,
                         "text": PROVIDERS[p].text(creator.post_for(item, c, p, url.replace("%7Bplatform%7D", p), cfg["format"], cfg["template"])),
                         "caption": ((c or {}).get("captions") or {}).get(p)} for p in platforms]
    s = get_settings()
    return {"gemini": {"configured": creator.configured(), "model": s.gemini_model}, "settings": cfg,
            "autopilot": data["autopilot"], "hours": data["hours"]}


async def _item(db, item_id: str, *, editable: bool = True) -> dict:
    item = await db[DIST_QUEUE].find_one({"_id": item_id})
    if item is None:
        raise HTTPException(404, "This post is no longer in the queue. Reload the page.")
    if editable and await db[DIST_SENDS].count_documents({"item_id": item_id, "status": {"$in": ["sending", "published"]}}):
        raise HTTPException(409, "This one is already out, so it can’t be changed.")
    return item


class GenerateIn(BaseModel):
    tone: Optional[Tone] = None


class EditIn(BaseModel):
    captions: Optional[Dict[str, str]] = None
    headline: Optional[str] = Field(default=None, max_length=creator.HEADLINE_MAX)
    style: Optional[Literal["photo", "facts", "brand"]] = None
    tone: Optional[Tone] = None

    @field_validator("captions")
    @classmethod
    def _captions(cls, v):
        if v is not None and (set(v) - set(PROVIDERS) or any(len(x) > 3000 for x in v.values())):
            raise ValueError("captions: known platforms only, at most 3000 characters each")
        return v


@router.get("")
async def page(db=Depends(get_db)):
    return await page_view(db)


@router.post("/items/{item_id}/generate")
async def generate(body: GenerateIn, item_id: str = ITEM, db=Depends(get_db)):
    item = await _item(db, item_id)
    try:
        await creator.generate(db, item, body.tone)
    except creator.CreatorError as e:
        raise HTTPException(502 if creator.configured() else 409, str(e))
    return await page_view(db)


@router.patch("/items/{item_id}")
async def edit(body: EditIn, item_id: str = ITEM, db=Depends(get_db)):
    await creator.save(db, await _item(db, item_id), body.captions, body.headline, body.style, body.tone)
    return await page_view(db)


class SettingsIn(BaseModel):
    platforms: List[str] = Field(min_length=1, max_length=20)
    format: Literal["image", "link"]
    style: Literal["photo", "facts", "brand"]
    template: Literal["classic", "headline", "split"] = "classic"
    tone: Tone
    auto: bool

    @field_validator("platforms")
    @classmethod
    def _platforms(cls, v):
        if set(v) - set(PROVIDERS):
            raise ValueError("platforms: known platforms only")
        return list(dict.fromkeys(v))


@router.put("/settings")
async def settings(body: SettingsIn, db=Depends(get_db)):
    if body.auto and not creator.configured():
        raise HTTPException(409, "Automatic publishing needs GEMINI_API_KEY in the API.")
    await creator.save_publish_settings(db, body.model_dump())
    return await page_view(db)


class PublishIn(BaseModel):
    key: str = Field(min_length=8, max_length=64, pattern=r"^[A-Za-z0-9-]+$")   # one per click: a repeat never posts twice


@router.post("/items/{item_id}/publish")
async def publish(body: PublishIn, item_id: str = ITEM, db=Depends(get_db)):
    """Post creation's own "Post now": sends what this screen shows to the item's accounts, in place of the queue's post."""
    item = await _item(db, item_id, editable=False)
    if not await db[DIST_CREATIONS].find_one({"_id": item["article"]["id"], "updated_at": {"$exists": True}}):
        await creator.save(db, item)      # nothing written yet: the default caption, with the chosen style
    cfg = await creator.publish_settings(db)
    res = await queue.publish_now(db, item_id, body.key, use_creation=True, platforms=cfg["platforms"])
    if res is None:
        raise HTTPException(404, "This post is no longer in the queue. Reload the page.")
    if res == "no_account":
        raise HTTPException(409, "No connected account on the platforms chosen in Publishing settings, so there is nothing to send.")
    if res == "nothing":
        raise HTTPException(409, "This post is already out or going out.")
    return await page_view(db)


@router.post("/items/{item_id}/later")
async def later(item_id: str = ITEM, db=Depends(get_db)):
    """Moves a post one hour on; the freed slot is filled by the next keyword. A moved post is kept by rebuilds."""
    item = await _item(db, item_id)
    if item.get("started") or aware(item["slot_at"]) <= queue.utcnow():     # the queue's clock (tests fix it)
        raise HTTPException(409, "Already going out, so it can’t be moved.")
    hour = timedelta(hours=1)
    await db[DIST_QUEUE].update_one({"_id": item_id}, {"$set": {"slot_at": aware(item["slot_at"]) + hour, "moved": True}})
    for s in await db[DIST_SENDS].find({"item_id": item_id}).to_list(length=100):
        await db[DIST_SENDS].update_one({"_id": s["_id"]}, {"$set": {"at": aware(s["at"]) + hour}})
    await queue.rebuild(db, "moved")
    return await page_view(db)


@router.post("/items/{item_id}/skip")
async def skip(item_id: str = ITEM, db=Depends(get_db)):
    res = await queue.skip(db, item_id)
    if res is None:
        raise HTTPException(404, "This post is no longer in the queue. Reload the page.")
    if res == "locked":
        raise HTTPException(409, "This one is already out, so it can’t be stopped.")
    return await page_view(db)
