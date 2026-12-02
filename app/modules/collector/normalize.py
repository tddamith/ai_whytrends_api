"""Normalisation shared by every source, so the same topic from different sources collapses to one record."""
import hashlib
import re
import unicodedata
from typing import Optional

_EDGE = re.compile(r"^[\W_]+|[\W_]+$", re.UNICODE)
_WS = re.compile(r"\s+")


def normalize_keyword(text: str) -> str:
    t = unicodedata.normalize("NFKC", text or "").casefold()
    t = t.replace("“", '"').replace("”", '"').replace("’", "'")
    t = _WS.sub(" ", t).strip()
    return _EDGE.sub("", t)


def topic_id(country: str, normalized: str) -> str:
    """Deterministic 24-hex id => the same (country, keyword) can never exist twice."""
    return hashlib.sha1(f"{country.upper()}|{normalized}".encode()).hexdigest()[:24]


def parse_traffic(label: Optional[str]) -> Optional[int]:
    """'2,000+' -> 2000, '1M+' -> 1_000_000. A LOWER BOUND bucket, not an exact volume."""
    if not label:
        return None
    m = re.match(r"^\s*([\d,.]+)\s*([KkMmBb]?)\s*\+?\s*$", label)
    if not m:
        digits = re.sub(r"[^\d]", "", label)
        return int(digits) if digits else None
    num = float(m.group(1).replace(",", ""))
    mult = {"": 1, "k": 1_000, "m": 1_000_000, "b": 1_000_000_000}[m.group(2).lower()]
    return int(num * mult)


_CATEGORY_WORDS = {
    "sports": "football soccer nba nfl mlb nhl cricket tennis golf rugby f1 formula olympic league cup match vs fc ufc boxing wrestling "
              "premier fifa uefa psg ipl bundesliga stadium coach goal score".split(),
    "politics": "election president minister government senate congress parliament vote trump biden harris prime policy law court "
                "tariff sanctions war ceasefire military party senator governor".split(),
    "business": "stock stocks market shares earnings bank inflation economy ipo crypto bitcoin ceo price fed rate trade merger "
                "dollar oil gold company".split(),
    "technology": "ai apple google microsoft iphone android openai nvidia tesla software app update launch chip meta samsung "
                  "windows cyber hack data".split(),
    "entertainment": "movie film trailer season episode netflix album song singer actor actress concert tour oscar grammy "
                     "celebrity music show series disney".split(),
    "health": "covid virus vaccine cancer hospital disease health flu outbreak doctor medical".split(),
    "science": "nasa space rocket earthquake storm hurricane climate weather asteroid study research moon mars".split(),
}


def classify_category(keyword: str, context: str = "") -> str:
    """Keyword heuristic. Results are flagged category_source='inferred' - it is NOT an official category."""
    words = set(re.findall(r"\w+", f"{keyword} {context}".casefold()))
    best, score = "other", 0
    for cat, vocab in _CATEGORY_WORDS.items():
        s = len(words.intersection(vocab)) + 2 * len(set(re.findall(r"\w+", keyword.casefold())).intersection(vocab))
        if s > score:
            best, score = cat, s
    return best
