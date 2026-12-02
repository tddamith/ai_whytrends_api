"""Group related articles into one story and detect duplicate / syndicated copies. Deterministic, no AI."""
from typing import Dict, List, Optional

from app.core.config import get_settings
from app.modules.news.service import Article
from app.modules.news.textsim import cosine, hamming, jaccard, shingles, tfidf


def _key_dt(a: Article):
    p = a.rec.get("published_at")
    return (p is None, p.timestamp() if p else 0, a.rec.get("discovered_via") != "trend")


def group(articles: List[Article]) -> Dict[str, Dict]:
    """Returns {article_id: {in_story, similarity, syndication_of, duplicate_kind, origin_id}}.
    A copy points at the earliest-published article it duplicates; independence is judged on origins only."""
    s = get_settings()
    info: Dict[str, Dict] = {a.id: {"in_story": False, "similarity": None, "syndication_of": None, "duplicate_kind": None, "origin_id": a.id} for a in articles}
    texted = [a for a in articles if a.text]

    # ---- duplicates / syndication (union-find over pairwise tests)
    parent = {a.id: a.id for a in texted}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    kind: Dict[str, str] = {}
    sh = {a.id: shingles(a.text) for a in texted}
    for i, a in enumerate(texted):
        for b in texted[i + 1:]:
            ra, rb = a.rec, b.rec
            k: Optional[str] = None
            if ra.get("canonical_url") and ra["canonical_url"] == rb.get("canonical_url"):
                k = "same_canonical_url"
            elif ra.get("content_hash") and ra["content_hash"] == rb.get("content_hash"):
                k = "identical_text"
            elif ra.get("simhash") and rb.get("simhash") and hamming(int(ra["simhash"], 16), int(rb["simhash"], 16)) <= 4:
                k = "near_duplicate"
            elif jaccard(sh[a.id], sh[b.id]) >= 0.6:
                k = "near_duplicate"
            if k:
                pa, pb = find(a.id), find(b.id)
                if pa != pb:
                    parent[pb] = pa
                kind[a.id] = kind[b.id] = kind.get(a.id) or kind.get(b.id) or k
    clusters: Dict[str, List[Article]] = {}
    for a in texted:
        clusters.setdefault(find(a.id), []).append(a)
    for members in clusters.values():
        if len(members) < 2:
            continue
        origin = sorted(members, key=_key_dt)[0]
        for m in members:
            info[m.id]["origin_id"] = origin.id
            if m.id != origin.id:
                info[m.id]["syndication_of"] = origin.id
                info[m.id]["duplicate_kind"] = kind.get(m.id) or "near_duplicate"

    # ---- same story: GDELT-discovered articles must resemble the trend's own articles
    docs = [f"{a.rec.get('title') or ''}. {a.text[:1500]}" for a in texted]
    vecs = dict(zip([a.id for a in texted], tfidf(docs))) if texted else {}
    seeds = [a for a in texted if a.rec.get("discovered_via") == "trend"]
    for a in articles:
        if a.id not in vecs:
            # unreadable seeds still belong to the story the trend feed attached them to; unreadable discoveries do not
            info[a.id]["in_story"] = a.rec.get("discovered_via") == "trend"
            continue
        if a.rec.get("discovered_via") == "trend":
            info[a.id]["in_story"] = True
            others = [vecs[o.id] for o in seeds if o.id != a.id]
            info[a.id]["similarity"] = round(max((cosine(vecs[a.id], o) for o in others), default=1.0), 3)
            continue
        ref = seeds or [o for o in texted if o.id != a.id]
        sim = max((cosine(vecs[a.id], vecs[o.id]) for o in ref if o.id != a.id), default=0.0)
        info[a.id]["similarity"] = round(sim, 3)
        info[a.id]["in_story"] = sim >= s.research_cluster_threshold
    return info
