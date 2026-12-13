"""The news card image is rendered by the website (POST /api/og-card: satori + sharp) and saved there under /uploads/og/.

Future AI images: implement BackgroundProvider and set `background_provider`; the card then uses its picture instead of the
article's. None is implemented on purpose."""
from typing import Any, Dict, Optional, Protocol

import httpx

from app.core.config import get_settings

_transport: Optional[httpx.AsyncBaseTransport] = None


class CardError(Exception):
    pass


class BackgroundProvider(Protocol):
    async def background_url(self, image_prompt: str) -> Optional[str]: ...


background_provider: Optional[BackgroundProvider] = None


def render_url() -> str:
    s = get_settings()
    base = s.distribution_site_url.rstrip("/")
    return s.og_render_url or (f"{base}/api/og-card" if base else "")


async def render(article: Dict[str, Any], post: Dict[str, Any], url: str = "") -> Dict[str, str]:
    """{"url": the saved 1200x630 link card (og:image), "path": where it was written on the web server, and from websites that draw
    it, "post_url": the 1080x1080 post image in the BuzzWhy post template, posted to Facebook as a photo}."""
    s = get_settings()
    target = url or render_url()
    if not target or not s.og_render_secret:
        raise CardError("The card renderer is not set up (OG_RENDER_SECRET, and OG_RENDER_URL or DISTRIBUTION_SITE_URL).")
    background = article.get("image")
    if background_provider is not None:
        background = await background_provider.background_url(post["image_prompt"]) or background
    excerpt = " ".join((article.get("excerpt") or "").split())
    summary = excerpt if len(excerpt) <= 150 else excerpt[:150].rsplit(" ", 1)[0].rstrip(",;:") + "…"
    payload = {"slug": article["slug"], "headline": post["card_headline"], "kicker": post["card_kicker"], "image": background,
               "summary": summary, "highlight": article.get("keyword") or ""}
    try:
        async with httpx.AsyncClient(timeout=30.0, trust_env=False, transport=_transport) as client:
            res = await client.post(target, json=payload, headers={"x-og-secret": s.og_render_secret})
    except httpx.HTTPError as e:
        raise CardError(f"Could not reach the card renderer ({type(e).__name__}).") from e
    if res.status_code != 200:
        raise CardError(f"The card renderer answered {res.status_code}. Is the website deployed with OG_RENDER_SECRET set?")
    return res.json()
