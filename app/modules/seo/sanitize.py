"""All article HTML is sanitised on the server before storage and before it can reach the public site. Allow-list only."""
import re
from typing import Optional

import nh3
from bs4 import BeautifulSoup

TAGS = {"p", "h2", "h3", "ul", "ol", "li", "strong", "em", "a", "blockquote", "br"}
ATTRS = {"a": {"href"}}
SCHEMES = {"http", "https"}
REL = "noopener noreferrer nofollow"


def clean_html(html: Optional[str]) -> str:
    out = nh3.clean(html or "", tags=TAGS, attributes=ATTRS, url_schemes=SCHEMES, link_rel=REL, strip_comments=True)
    # internal (relative) links are not allowed through nh3's scheme filter: they are re-added only by the link service, as structured data
    return re.sub(r"<p>\s*</p>", "", out).strip()


def text_of(html: str) -> str:
    return re.sub(r"\s+", " ", BeautifulSoup(html or "", "lxml").get_text(" ", strip=True)).strip()


def plain(text: Optional[str], limit: int = 500) -> str:
    """Single-line plain text (titles, descriptions, headings): no markup at all."""
    return re.sub(r"\s+", " ", nh3.clean(text or "", tags=set())).strip()[:limit]
