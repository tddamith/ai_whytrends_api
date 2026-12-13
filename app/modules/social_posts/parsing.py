"""Reads and checks Claude's answer. Pure functions (tests/test_social_posts.py)."""
import json
import re
from typing import Any, Dict, List

CAPTION_MAX, HEADLINE_MAX, KICKER_MAX, IMAGE_PROMPT_MAX = 600, 70, 24, 500


class InvalidPost(ValueError):
    pass


def truncate(text: str, limit: int = HEADLINE_MAX) -> str:
    """At most `limit` characters, cut at a word boundary with an ellipsis."""
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    cut = text[:limit - 1]
    if text[limit - 1] != " " and " " in cut:        # the cut fell inside a word: drop that word
        head = cut.rsplit(" ", 1)[0]
        if len(head) >= limit // 2:                  # one enormous word: cut it rather than lose most of the line
            cut = head
    return cut.rstrip(" ,;:.-–—") + "…"


def extract_json(text: str) -> Dict[str, Any]:
    """The first {...} object in the answer, with or without ``` fences or chatter around it."""
    text = re.sub(r"```[a-zA-Z]*", "", text or "")
    decoder = json.JSONDecoder()
    start = text.find("{")
    while start != -1:
        try:
            value, _ = decoder.raw_decode(text, start)
            if isinstance(value, dict):
                return value
        except ValueError:
            pass
        start = text.find("{", start + 1)
    raise InvalidPost("the answer holds no JSON object")


def hashtags(value: Any) -> List[str]:
    out: List[str] = []
    for raw in value if isinstance(value, list) else []:
        if not isinstance(raw, str):
            continue
        words = [w for w in re.split(r"[^\w]+", raw.lstrip("#")) if w]
        tag = words[0] if len(words) == 1 else "".join(w[:1].upper() + w[1:] for w in words)
        if tag and not tag.isdigit() and f"#{tag}".lower() not in (t.lower() for t in out):
            out.append(f"#{tag}")
    return out[:5]


def clean_caption(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    text = re.sub(r"https?://\S+", "", value)
    return "\n".join(line.strip() for line in text.strip().splitlines() if line.strip())


def parse_post(text: str) -> Dict[str, Any]:
    data = extract_json(text)
    caption, tags = clean_caption(data.get("caption")), hashtags(data.get("hashtags"))
    headline = data.get("card_headline") if isinstance(data.get("card_headline"), str) else ""
    kicker = data.get("card_kicker") if isinstance(data.get("card_kicker"), str) else ""
    image_prompt = data.get("image_prompt") if isinstance(data.get("image_prompt"), str) else ""
    kicker = " ".join(kicker.upper().split()[:2])[:KICKER_MAX]
    problems = [name for name, bad in (("caption", not caption or len(caption) > CAPTION_MAX), ("hashtags", len(tags) < 3), ("card_headline", not headline.strip()),
                                       ("card_kicker", not kicker), ("image_prompt", not image_prompt.strip())) if bad]
    if problems:
        raise InvalidPost("missing or invalid: " + ", ".join(problems))
    return {"caption": caption, "hashtags": tags, "card_headline": truncate(headline), "card_kicker": kicker, "image_prompt": image_prompt.strip()[:IMAGE_PROMPT_MAX]}
