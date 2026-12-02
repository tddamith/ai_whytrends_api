"""Pure-Python text similarity: simhash (near-duplicate), shingles (copied passages), tf-idf cosine (same story)."""
import hashlib
import math
import re
from collections import Counter
from typing import Dict, List, Set

_WORD = re.compile(r"[^\W_]{3,}", re.UNICODE)
_STOP = set("""the and for that with this from have has had was were are been will would could should about after before their there they them
what when where which while who whom whose into over under than then also its his her she him our your you not but all any can more most
said says say new one two out off per via such these those just like very much many some other another only both each""".split())


def tokens(text: str) -> List[str]:
    return [w for w in (m.group(0).casefold() for m in _WORD.finditer(text or "")) if w not in _STOP]


def simhash64(text: str) -> int:
    v = [0] * 64
    for tok, n in Counter(tokens(text)).items():
        h = int.from_bytes(hashlib.md5(tok.encode()).digest()[:8], "big")
        for i in range(64):
            v[i] += n if (h >> i) & 1 else -n
    return sum(1 << i for i in range(64) if v[i] > 0)


def hamming(a: int, b: int) -> int:
    return bin(a ^ b).count("1")


def shingles(text: str, k: int = 5) -> Set[int]:
    t = [w.casefold() for w in re.findall(r"\w+", text or "")]
    return {hash(" ".join(t[i:i + k])) for i in range(max(0, len(t) - k + 1))}


def jaccard(a: Set[int], b: Set[int]) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0


def tfidf(docs: List[str]) -> List[Dict[str, float]]:
    toks = [Counter(tokens(d)) for d in docs]
    df: Counter = Counter()
    for c in toks:
        df.update(c.keys())
    n = len(docs)
    return [{w: (1 + math.log(f)) * (math.log((1 + n) / (1 + df[w])) + 1) for w, f in c.items()} for c in toks]


def cosine(a: Dict[str, float], b: Dict[str, float]) -> float:
    if not a or not b:
        return 0.0
    dot = sum(v * b.get(w, 0.0) for w, v in a.items())
    na, nb = math.sqrt(sum(v * v for v in a.values())), math.sqrt(sum(v * v for v in b.values()))
    return dot / (na * nb) if na and nb else 0.0


def normalize_for_match(s: str) -> str:
    """Canonical form used to check that a quoted passage really occurs in a source."""
    s = (s or "").replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"').replace("–", "-").replace("—", "-")
    return re.sub(r"\s+", " ", s).strip().casefold()
