"""The Page connected under Social distribution (no separate token in .env). Reuses that module's Graph API calls."""
from typing import Dict, Optional, Tuple

from app.core.database import DIST_ACCOUNTS
from app.modules.distribution import crypto
from app.modules.distribution import service as accounts
from app.modules.distribution.providers import PROVIDERS, PlatformError, Revoked, _call

PROVIDER = PROVIDERS["facebook"]


async def page(db) -> Optional[Tuple[dict, str]]:
    """(account row, page token) of the connected Page: the Worldwide one when there are several."""
    rows = [r for r in await db[DIST_ACCOUNTS].find({"platform": "facebook"}).to_list(length=50) if accounts.view(r)["status"] != "reconnect_needed"]
    if not rows:
        return None
    row = next((r for r in rows if r.get("workspace") == "WW"), rows[0])
    try:
        return row, await accounts.fresh_token(db, row)
    except (Revoked, crypto.TokenKeyError) as e:
        await accounts.mark_revoked(db, row["_id"], str(e))
        raise PlatformError("Facebook access was withdrawn. Reconnect the Page under Connected accounts.") from e


async def scrape(url: str, token: str) -> None:
    """Asks Facebook to read the page again, so it picks up the new og:image."""
    await _call("POST", PROVIDER._graph(""), data={"id": url, "scrape": "true", "access_token": token})


async def post_photo(row: dict, token: str, message: str, photo_url: str) -> Dict[str, str]:
    """A photo post: the picture shows in full in the feed (link previews drop or crop it); the link goes in the message."""
    data = await _call("POST", PROVIDER._graph(f"{row['external_id']}/photos"), data={"url": photo_url, "caption": message, "access_token": token})
    pid = data.get("post_id") or data["id"]
    return {"id": pid, "url": f"https://www.facebook.com/{pid}"}


async def post_link(row: dict, token: str, message: str, link: str) -> Dict[str, str]:
    data = await _call("POST", PROVIDER._graph(f"{row['external_id']}/feed"), data={"message": message, "link": link, "access_token": token})
    return {"id": data["id"], "url": f"https://www.facebook.com/{data['id']}"}
