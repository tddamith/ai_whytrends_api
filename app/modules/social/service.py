"""Trending social posts from Reddit's public JSON. Output is a strict whitelist (no raw Reddit fields leak through)."""
import json
from datetime import datetime, timezone
from typing import Any, Dict, List

from app.core.config import get_settings
from app.modules.collector import http as chttp
from app.modules.collector.models import CollectorError

REDDIT = "https://www.reddit.com"


class SocialUnavailable(Exception):
    pass


def _https(url: Any) -> Any:
    return url if isinstance(url, str) and url.startswith("https://") else None


def parse_posts(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for child in ((payload.get("data") or {}).get("children") or []):
        d = child.get("data") or {}
        if child.get("kind") != "t3" or d.get("over_18") or d.get("stickied") or d.get("removed_by_category") or not d.get("title"):
            continue
        out.append({
            "id": d.get("id"), "title": str(d["title"]).strip()[:300], "subreddit": d.get("subreddit"),
            "url": f"{REDDIT}{d.get('permalink', '')}", "domain": d.get("domain"),
            "score": int(d.get("score") or 0), "comments": int(d.get("num_comments") or 0),
            "thumbnail": _https(d.get("thumbnail")), "flair": d.get("link_flair_text"),
            "created_at": datetime.fromtimestamp(float(d.get("created_utc") or 0), tz=timezone.utc).isoformat(),
            "platform": "reddit",
        })
    return out


async def trending_posts() -> Dict[str, Any]:
    s = get_settings()
    try:
        body, _ = await chttp.fetch_bytes(
            f"{REDDIT}/r/{s.social_reddit_subreddits}/hot.json",
            {"limit": min(max(s.social_max_items, 1), 100), "raw_json": 1},
            headers={"User-Agent": s.social_user_agent, "Accept": "application/json"})
        items = parse_posts(json.loads(body))
    except (CollectorError, ValueError, AttributeError) as e:
        raise SocialUnavailable(str(e)) from e
    items.sort(key=lambda p: p["score"], reverse=True)
    return {"platform": "reddit", "fetched_at": datetime.now(timezone.utc).isoformat(), "items": items}
