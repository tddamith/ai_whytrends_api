"""Rule-based keyword classification. Intent is a heuristic (flagged `intent_rule`), not data from Google."""
import re
from typing import Iterable, Tuple

QUESTION_START = ("who", "what", "why", "how", "when", "where", "which", "is", "are", "can", "does", "do", "will", "should", "was", "were")
_COMMERCIAL = re.compile(r"\b(buy|price|prices|pricing|cheap|cheapest|best|deal|deals|discount|coupon|review|reviews|compare|comparison|for sale|near me|order|cost|hire|tickets?|subscription)\b", re.I)
_NAVIGATIONAL = re.compile(r"\b(login|log in|sign in|sign up|official (site|website)|website|homepage|portal|customer service|contact number|app download)\b|\.(com|org|net|gov|co)\b", re.I)


def is_question(kw: str) -> bool:
    k = kw.strip().lower()
    return k.endswith("?") or k.split(" ", 1)[0] in QUESTION_START and len(k.split()) >= 3


def shape(kw: str) -> str:
    """question | long_tail (4+ words) | head"""
    if is_question(kw):
        return "question"
    return "long_tail" if len(kw.split()) >= 4 else "head"


def intent(kw: str, publishers: Iterable[str] = ()) -> Tuple[str, str]:
    """-> (informational | navigational | commercial, rule that fired)"""
    k = re.sub(r"\s+", " ", kw.casefold()).strip()
    for p in publishers:
        pn = re.sub(r"\s+", " ", (p or "").casefold()).strip()
        if len(pn) >= 4 and pn in k:
            return "navigational", "names a publisher/site"
    if _NAVIGATIONAL.search(k):
        return "navigational", "navigational wording"
    if _COMMERCIAL.search(k):
        return "commercial", "commercial wording"
    return "informational", "default (news/information)"
