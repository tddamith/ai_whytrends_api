"""Reusable SEO content services:
  ContentResearchService, SEOContentService, MetadataGenerationService, HeadingGenerationService,
  InternalLinkSuggestionService, ContentQualityService.
They hold no state; the generation pipeline and the editor endpoints compose them."""
import re
import unicodedata
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from app.core.config import get_settings
from app.core.database import KEYWORDS, NEWS_ARTICLES, SEO_ARTICLES, utcnow
from app.modules.news.textsim import cosine, jaccard, normalize_for_match, shingles, tfidf, tokens
from app.modules.seo.sanitize import clean_html, plain, text_of
from app.modules.seo.schemas import CATEGORIES, GeneratedArticle


class NoKeywords(Exception):
    pass


class NotEnoughFacts(Exception):
    pass


def category_slug(category: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (category or "other").lower()).strip("-") or "other"


# ============================================================================================ ContentResearchService
class ContentResearchService:
    """Turns a completed research report + keyword research into the ONLY material the writer may use."""

    @staticmethod
    async def keyword_set(db, research_id: str, geo: Optional[str], language: Optional[str], primary_id: Optional[str], secondary_ids: Optional[List[str]]) -> Dict[str, Any]:
        base: Dict[str, Any] = {"research_id": research_id}
        if geo:
            base["geo"] = geo.upper()
        if language:
            base["language"] = language
        primary = None
        if primary_id:
            primary = await db[KEYWORDS].find_one({"_id": primary_id, "research_id": research_id})
        primary = primary or await db[KEYWORDS].find_one({**base, "selection": "primary"}) or await db[KEYWORDS].find_one({**base, "classification": "primary"})
        if not primary:
            raise NoKeywords("No primary keyword exists for this report. Run keyword research first.")
        scope = {"research_id": research_id, "geo": primary["geo"], "language": primary["language"]}
        if secondary_ids:
            secondary = await db[KEYWORDS].find({**scope, "_id": {"$in": secondary_ids}}).to_list(length=20)
        else:
            secondary = await db[KEYWORDS].find({**scope, "selection": "secondary"}).to_list(length=20) or \
                await db[KEYWORDS].find({**scope, "classification": "secondary"}).limit(5).to_list(length=5)
        questions = await db[KEYWORDS].find({**scope, "classification": "question"}).sort("relevance", -1).limit(5).to_list(length=5)
        return {"primary": primary, "secondary": [d for d in secondary if d["_id"] != primary["_id"]][:5], "questions": questions, "geo": primary["geo"], "language": primary["language"]}

    @staticmethod
    def build_pack(report: Dict[str, Any], kw: Dict[str, Any]) -> Dict[str, Any]:
        facts: List[Dict[str, Any]] = []
        for tier, src in (("verified", report.get("verified_facts", [])), ("single_source", report.get("single_source_facts", []))):
            for f in src:
                facts.append({"id": f"F{len(facts) + 1}", "tier": tier, "statement": f["statement"],
                              "sources": [{"article_id": s.get("article_id"), "publisher": s.get("publisher"), "url": s.get("url"), "published_at": s.get("published_at"), "quote": s.get("quote")} for s in f.get("sources", [])]})
        if not facts:
            raise NotEnoughFacts("This report has no verified or single-source facts to write from.")
        conflicts = [{"id": f"C{i + 1}", "topic": c["topic"], "positions": [{"statement": p["statement"], "publishers": sorted({s.get("publisher") or "unknown" for s in p.get("sources", [])})} for p in c["positions"]]}
                     for i, c in enumerate(report.get("conflicting_facts", []))]
        sources = [{"id": f"S{i + 1}", "article_id": s["article_id"], "publisher": s.get("publisher") or s.get("domain"), "title": s.get("title"), "url": s["url"], "published_at": s.get("published_at")}
                   for i, s in enumerate(x for x in report.get("sources", []) if x.get("used_for_analysis"))]

        def kwi(d: Dict[str, Any]) -> Dict[str, Any]:
            m = d.get("metrics") or {}
            return {"keyword": d["keyword"], "intent": d.get("intent"), "google_avg_monthly_searches": m.get("avg_monthly_searches"), "ad_competition": m.get("competition")}
        loc = report.get("event_location_detail") or {}
        return {"topic": report["topic"], "trend_country": report["trend_country"], "event": report.get("event"), "category": report.get("category"),
                "event_location": report.get("event_location") if loc.get("status") == "grounded" else None, "geo": kw["geo"], "language": kw["language"],
                "facts": facts, "conflicts": conflicts, "sources": sources,
                "keywords": {"primary": kwi(kw["primary"]), "secondary": [kwi(d) for d in kw["secondary"]], "questions": [d["keyword"] for d in kw["questions"]]}}


# ============================================================================================ MetadataGenerationService
class MetadataGenerationService:
    @staticmethod
    def slugify(text: str, limit: int = 70) -> str:
        t = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
        t = re.sub(r"[^a-z0-9]+", "-", t).strip("-")
        if len(t) > limit:
            t = t[:limit].rsplit("-", 1)[0] if "-" in t[:limit] else t[:limit]
        return t or "article"

    @staticmethod
    async def unique_slug(db, base: str, exclude_id: Optional[str] = None) -> str:
        base = MetadataGenerationService.slugify(base)
        for n in range(1, 200):
            cand = base if n == 1 else f"{base[:66]}-{n}"
            q: Dict[str, Any] = {"$or": [{"slug": cand}, {"live.slug_history": cand}, {"live.slug": cand}]}
            if exclude_id:
                q["_id"] = {"$ne": exclude_id}
            if not await db[SEO_ARTICLES].find_one(q, {"_id": 1}):
                return cand
        return f"{base[:60]}-{int(utcnow().timestamp())}"

    @staticmethod
    def trim(text: str, limit: int) -> str:
        t = plain(text, 1000)
        if len(t) <= limit:
            return t
        cut = t[:limit - 1].rsplit(" ", 1)[0].rstrip(" ,;:-–—")
        return cut + "…"

    @staticmethod
    def finalize(c: Dict[str, Any]) -> Dict[str, Any]:
        c["headline"] = plain(c.get("headline"), 200)
        c["seo_title"] = MetadataGenerationService.trim(c.get("seo_title") or c["headline"], 60)
        c["meta_description"] = MetadataGenerationService.trim(c.get("meta_description") or c.get("excerpt") or "", 155)
        c["excerpt"] = MetadataGenerationService.trim(c.get("excerpt") or c["meta_description"], 220)
        c["h1"] = plain(c.get("h1") or c["headline"], 200)
        tags = []
        for t in c.get("tags") or []:
            t = re.sub(r"\s+", " ", plain(t, 40)).strip().lower()
            if t and t not in tags:
                tags.append(t)
        c["tags"] = tags[:8]
        c["category"] = c.get("category") if c.get("category") in CATEGORIES else "Other"
        c["category_slug"] = category_slug(c["category"])
        return c


# ============================================================================================ HeadingGenerationService
class HeadingGenerationService:
    @staticmethod
    def normalize(sections: List[Dict[str, Any]], valid_fact_ids: set) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for s in sections[:12]:
            heading = plain(s.get("heading"), 120)
            html = clean_html(s.get("html"))
            if not heading or not text_of(html):
                continue
            level = 3 if s.get("level") == 3 else 2
            if level == 3 and not any(x["level"] == 2 for x in out):
                level = 2                                    # an H3 needs an H2 above it
            if out and out[-1]["heading"].casefold() == heading.casefold():
                continue
            out.append({"id": f"s{len(out) + 1}", "heading": heading, "level": level, "html": html,
                        "fact_ids": [f for f in (s.get("fact_ids") or []) if f in valid_fact_ids]})
        return out

    @staticmethod
    def outline(c: Dict[str, Any]) -> List[Dict[str, Any]]:
        return [{"level": 1, "text": c.get("h1")}] + [{"level": s["level"], "text": s["heading"]} for s in c.get("sections", [])]


# ============================================================================================ InternalLinkSuggestionService
class InternalLinkSuggestionService:
    """Links only to things that exist: published articles, and our category/country pages. Never invents URLs."""

    @staticmethod
    async def suggest(db, c: Dict[str, Any], geo: str, exclude_id: Optional[str] = None, limit: int = 4) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        docs = await db[SEO_ARTICLES].find({"publication.state": "published", "_id": {"$ne": exclude_id}}).limit(300).to_list(length=300)
        if docs:
            me = " ".join([c.get("headline") or "", c.get("primary_keyword") or "", " ".join(c.get("tags") or []), c.get("excerpt") or ""])
            texts = [me] + [" ".join([d["live"]["content"]["headline"], d["live"]["content"].get("primary_keyword") or "", " ".join(d["live"]["content"].get("tags") or []), d["live"]["content"].get("excerpt") or ""]) for d in docs]
            vecs = tfidf(texts)
            scored = []
            for d, v in zip(docs, vecs[1:]):
                lc = d["live"]["content"]
                s = cosine(vecs[0], v) + (0.08 if lc.get("category") == c.get("category") else 0) + (0.05 if d.get("geo") == geo else 0)
                if s >= 0.22:
                    scored.append((s, d, lc))
            for s, d, lc in sorted(scored, key=lambda x: -x[0])[:limit]:
                out.append({"kind": "article", "slug": d["live"]["slug"], "title": lc["headline"], "anchor": lc.get("primary_keyword") or lc["headline"], "reason": f"related story (similarity {s:.2f})"})
        if c.get("category_slug"):
            out.append({"kind": "category", "slug": c["category_slug"], "title": c["category"], "anchor": f"more {c['category'].lower()} news", "reason": "category page"})
        if geo:
            out.append({"kind": "country", "slug": geo.upper(), "title": geo.upper(), "anchor": f"news from {geo.upper()}", "reason": "country page"})
        return out


# ============================================================================================ ContentQualityService
CLICKBAIT = re.compile(r"\b(you won'?t believe|shocking|jaw[- ]dropping|what happened next|this one trick|will blow your mind|unbelievable|gone wrong|destroyed|slams|exposed)\b", re.I)
UNCERTAIN = re.compile(r"\b(reports differ|accounts differ|conflict(ing)?|disagree|differing|unclear|not (yet )?confirmed|according to|reportedly|has not been verified|it is not clear|varies|differ)\b", re.I)
NUM = re.compile(r"(?<![\w.])\d[\d,]*(?:\.\d+)?%?")
QUOTE = re.compile(r"[“\"]([^”\"]{12,300})[”\"]")


def body_text(c: Dict[str, Any]) -> str:
    parts = [c.get("intro_html") or ""] + [s["html"] for s in c.get("sections", [])] + [f["answer_html"] for f in c.get("faqs", [])]
    return text_of(" ".join(parts))


def compose_body(c: Dict[str, Any]) -> str:
    html = [c.get("intro_html") or ""]
    for s in c.get("sections", []):
        html.append(f"<h{s['level']}>{plain(s['heading'], 160).replace('&', '&amp;').replace('<', '&lt;')}</h{s['level']}>{s['html']}")
    return "".join(html)


def kw_present(kw: str, text: str) -> bool:
    kt = [w for w in re.findall(r"\w+", (kw or "").casefold()) if len(w) > 2]
    tt = text.casefold()
    return bool(kt) and all(w[:max(4, len(w) - 2)] in tt for w in kt)


def _nums(text: str) -> set:
    return {n.replace(",", "").rstrip("%").rstrip(".") for n in NUM.findall(text or "")}


class ContentQualityService:
    @staticmethod
    def grounding(c: Dict[str, Any]) -> Tuple[str, set]:
        parts = [c.get("event_title") or "", c.get("event_location") or "", c.get("topic") or "", c.get("primary_keyword") or "", " ".join(c.get("secondary_keywords") or [])]
        allowed = set()
        for f in c.get("facts", []):
            parts.append(f["statement"])
            parts += [s.get("quote") or "" for s in f.get("sources", [])]
        for s in c.get("sources", []):
            parts.append(s.get("title") or "")
            m = re.match(r"(\d{4})-(\d{2})-(\d{2})", s.get("published_at") or "")
            if m:
                allowed |= {str(int(x)) for x in m.groups()} | {m.group(1)}
        for cf in c.get("conflicts", []):
            parts += [cf["topic"]] + [p["statement"] for p in cf["positions"]]
        txt = " ".join(parts)
        return txt, _nums(txt) | allowed

    @staticmethod
    async def run(db, c: Dict[str, Any]) -> Dict[str, Any]:
        s = get_settings()
        checks: List[Dict[str, Any]] = []

        def add(cid: str, ok: bool, label: str, detail: str = "", sev: str = "fail") -> None:
            checks.append({"id": cid, "label": label, "status": "pass" if ok else sev, "detail": detail})
        pk = c.get("primary_keyword") or ""
        body, bhtml = body_text(c), c.get("body_html") or compose_body(c)
        words = len(re.findall(r"\w+", body))
        intro = text_of(c.get("intro_html") or "")
        gtext, gnums = ContentQualityService.grounding(c)
        gnorm = normalize_for_match(gtext)

        t = c.get("seo_title") or ""
        add("title_length", 20 <= len(t) <= 60, "SEO title length (20-60 characters)", f"{len(t)} characters", "fail" if not t else "warn")
        m = c.get("meta_description") or ""
        add("meta_length", 70 <= len(m) <= 155, "Meta description length (70-155 characters)", f"{len(m)} characters", "fail" if not m else "warn")
        add("slug_valid", bool(re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", c.get("slug") or "")) and len(c.get("slug") or "") <= 80, "URL slug is lowercase words with hyphens", c.get("slug") or "missing")
        add("keyword_in_title", kw_present(pk, t), "Primary keyword in the SEO title", pk, "warn")
        add("keyword_in_h1", kw_present(pk, c.get("h1") or ""), "Primary keyword in the H1", pk, "warn")
        add("keyword_in_intro", kw_present(pk, intro), "Primary keyword in the introduction", pk, "warn")
        add("keyword_in_meta", kw_present(pk, m), "Primary keyword in the meta description", pk, "warn")
        occ = len(re.findall(re.escape(pk.casefold()), body.casefold())) if pk else 0
        dens = (occ * max(1, len(pk.split())) / max(words, 1)) * 100
        add("keyword_stuffing", not (dens > 4 or occ > 8), "No keyword stuffing", f"{occ} uses, {dens:.1f}% of the words", "fail")
        if 2.5 < dens <= 4 or 5 < occ <= 8:
            checks[-1] = {**checks[-1], "status": "warn", "detail": checks[-1]["detail"] + " (high)"}
        secs = c.get("sections", [])
        h2 = [x for x in secs if x["level"] == 2]
        add("headings_structure", len(h2) >= 2, "At least two H2 sections", f"{len(h2)} H2, {len(secs) - len(h2)} H3", "warn")
        add("headings_not_stuffed", not (secs and sum(1 for x in secs if kw_present(pk, x["heading"])) / len(secs) > 0.5), "Keyword not repeated in most headings", "", "warn")
        add("word_count", words >= s.seo_min_words_warn, f"Article length (at least {s.seo_min_words_warn} words)", f"{words} words", "fail" if words < s.seo_min_words_fail else "warn")
        srcs = c.get("sources", [])
        add("sources_present", bool(srcs) and all(x.get("url") for x in srcs), "Source references are listed", f"{len(srcs)} sources")
        pubs = [(x.get("publisher") or "").casefold() for x in srcs if x.get("publisher")]
        add("attribution", any(p and p in body.casefold() for p in pubs) or bool(re.search(r"\baccording to\b|\breported\b", body, re.I)), "Claims are attributed to sources in the text", "")

        bad_nums = sorted(n for n in _nums(body + " " + (c.get("headline") or "") + " " + (c.get("h1") or "")) if n not in gnums)
        add("grounded_numbers", not bad_nums, "Every number appears in the verified facts", ("Not found in the facts: " + ", ".join(bad_nums[:8])) if bad_nums else "")
        bad_q = [q for q in QUOTE.findall(body) if normalize_for_match(q) not in gnorm]
        add("grounded_quotes", not bad_q, "Every quotation appears verbatim in a source", ("Unverified quote: “" + bad_q[0][:80] + "…”") if bad_q else "")
        if c.get("conflicts"):
            add("conflicts_disclosed", bool(UNCERTAIN.search(body)), "Conflicting reports are disclosed as uncertain", f"{len(c['conflicts'])} conflict(s) in the research")
        if any(f["tier"] == "single_source" for f in c.get("facts", [])):
            add("single_source_caveat", bool(re.search(r"\baccording to\b|\breportedly\b|\breported\b|\bsaid\b", body, re.I)), "Single-source claims are attributed", "", "warn")
        hl = c.get("headline") or ""
        add("headline_clickbait", not CLICKBAIT.search(hl), "Headline is not clickbait", hl, "fail")
        add("headline_length", 20 <= len(hl) <= 110, "Headline length (20-110 characters)", f"{len(hl)} characters", "warn")
        sent = [x for x in re.split(r"(?<=[.!?])\s+", body) if x.strip()]
        avg = sum(len(x.split()) for x in sent) / max(len(sent), 1)
        add("readability", avg <= 28, "Readable sentence length (average <= 28 words)", f"average {avg:.0f} words", "warn")
        add("image_brief", bool((c.get("image_brief") or {}).get("alt_text")), "Image brief has alt text", "", "warn")

        # originality: how much of each stored source excerpt (and verified quote) reappears in our text
        bsh = shingles(body, 6)
        copy_hits = []
        ex = [(d.get("publisher") or d.get("domain"), d.get("excerpt") or "") for d in await db[NEWS_ARTICLES].find({"_id": {"$in": [x.get("article_id") for x in srcs if x.get("article_id")]}}).to_list(length=30)]
        ex += [("quote", s.get("quote") or "") for f in c.get("facts", []) for s in f.get("sources", [])]
        for who, text in ex:
            ssh = shingles(text, 6)
            if len(ssh) >= 8 and len(bsh & ssh) / len(ssh) >= 0.4:
                copy_hits.append(who)
        add("originality", not copy_hits, "Text is original, not copied from sources", ("Close to: " + ", ".join(sorted({str(x) for x in copy_hits}))) if copy_hits else "")

        # internal links must resolve
        bad_links = []
        for l in c.get("internal_links", []):
            if l["kind"] == "article" and not await db[SEO_ARTICLES].find_one({"live.slug": l["slug"], "publication.state": "published"}, {"_id": 1}):
                bad_links.append(l["slug"])
        add("internal_links_valid", not bad_links, "Internal links point to published pages", ", ".join(bad_links), "warn")

        fails = sum(1 for x in checks if x["status"] == "fail")
        warns = sum(1 for x in checks if x["status"] == "warn")
        return {"passed": fails == 0, "score": max(0, 100 - 15 * fails - 5 * warns), "fails": fails, "warnings": warns, "checks": checks, "word_count": words, "checked_at": utcnow()}


# ============================================================================================ SEOContentService
class SEOContentService:
    """Produces the article content: LLM structured output when available, else a rules-based fact sheet (no invented prose)."""

    def __init__(self, llm):
        self.llm = llm

    async def write(self, db, pack: Dict[str, Any], kw: Dict[str, Any], instructions: Optional[str], exclude_id: Optional[str]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        warnings: List[str] = []
        meta: Dict[str, Any] = {"mode": "ai", "model": getattr(self.llm, "model", None), "warnings": warnings}
        gen: Optional[GeneratedArticle] = None
        if self.llm is not None:
            gen = await self.llm.generate(pack, instructions)          # AIError propagates; the caller records it
        else:
            meta.update(mode="rules_no_ai", model=None)
            warnings.append("ai_unavailable: set OPENAI_API_KEY and regenerate to get written prose. This draft only restates the verified facts.")
        fact_ids = {f["id"] for f in pack["facts"]}
        raw = gen.model_dump() if gen else self.rules_article(pack)
        sections = HeadingGenerationService.normalize(raw["sections"], fact_ids)
        primary = pack["keywords"]["primary"]["keyword"]
        c: Dict[str, Any] = {
            "headline": raw["headline"], "seo_title": raw["seo_title"], "meta_description": raw["meta_description"], "slug": raw.get("slug") or primary,
            "primary_keyword": primary, "secondary_keywords": [k["keyword"] for k in pack["keywords"]["secondary"]], "search_intent": raw["search_intent"],
            "h1": raw["h1"], "intro_html": clean_html(raw["intro_html"]), "sections": sections, "excerpt": raw["excerpt"], "tags": raw["tags"], "category": raw["category"],
            "faqs": [{"question": plain(f["question"], 200), "answer_html": clean_html(f["answer_html"])} for f in raw["faqs"] if f.get("fact_ids") and text_of(f["answer_html"])][:6],
            "image_brief": {k: plain(v, 600) for k, v in raw["image_brief"].items()}, "featured_image": None,
            "uncertainty_notes": [plain(x, 300) for x in raw["uncertainty_notes"]][:8],
            "event_title": pack.get("event"), "event_location": pack.get("event_location"), "topic": pack["topic"],
            "facts": [{"id": f["id"], "tier": f["tier"], "statement": f["statement"], "sources": f["sources"]} for f in pack["facts"]],
            "conflicts": pack["conflicts"], "sources": [{k: s[k] for k in ("article_id", "publisher", "title", "url", "published_at")} for s in pack["sources"]],
        }
        if gen and not c["sections"]:
            warnings.append("model_returned_no_sections")
        if gen:
            used = set(raw["used_fact_ids"]) | {f for s in sections for f in s["fact_ids"]}
            if not used & fact_ids:
                warnings.append("model_cited_no_known_facts")
        c = MetadataGenerationService.finalize(c)
        c["slug"] = await MetadataGenerationService.unique_slug(db, raw.get("slug") or primary or c["headline"], exclude_id)
        c["internal_links"] = await InternalLinkSuggestionService.suggest(db, c, pack["geo"], exclude_id)
        return SEOContentService.finish(c), meta

    @staticmethod
    def finish(c: Dict[str, Any]) -> Dict[str, Any]:
        c["body_html"] = compose_body(c)
        c["word_count"] = len(re.findall(r"\w+", body_text(c)))
        c["reading_minutes"] = max(1, round(c["word_count"] / 220))
        return c

    @staticmethod
    def rules_article(pack: Dict[str, Any]) -> Dict[str, Any]:
        """No-AI fallback: restates verified facts with attribution. Nothing is written that the research did not already say."""
        pk = pack["keywords"]["primary"]
        ver = [f for f in pack["facts"] if f["tier"] == "verified"]
        single = [f for f in pack["facts"] if f["tier"] == "single_source"]

        def li(f: Dict[str, Any]) -> str:
            pubs = sorted({s.get("publisher") for s in f["sources"] if s.get("publisher")})
            return f"<li>{plain(f['statement'], 400)}" + (f" ({'; '.join(pubs)})" if pubs else "") + "</li>"
        title = pack.get("event") or pack["topic"]
        first = (ver or single)[0]
        sections: List[Dict[str, Any]] = []
        if ver:
            sections.append({"heading": "What we know", "level": 2, "html": "<ul>" + "".join(li(f) for f in ver) + "</ul>", "fact_ids": [f["id"] for f in ver]})
        if single:
            sections.append({"heading": "Reported by one source", "level": 2, "html": "<p>The following was reported by a single publisher and has not been confirmed elsewhere.</p><ul>" + "".join(li(f) for f in single) + "</ul>", "fact_ids": [f["id"] for f in single]})
        for cf in pack["conflicts"]:
            sections.append({"heading": "Where reports differ", "level": 2, "html": f"<p>Reports differ on: {plain(cf['topic'], 200)}.</p><ul>" + "".join(f"<li>{plain(p['statement'], 300)} ({'; '.join(p['publishers'])})</li>" for p in cf["positions"]) + "</ul>", "fact_ids": []})
        return {"headline": title, "seo_title": title, "meta_description": plain(first["statement"], 155), "slug": pk["keyword"], "search_intent": pk.get("intent") or "informational",
                "h1": title, "intro_html": f"<p>{plain(first['statement'], 400)}</p>", "sections": sections, "excerpt": plain(first["statement"], 220),
                "tags": [t for t in [pk["keyword"]] + [k["keyword"] for k in pack["keywords"]["secondary"]]][:6], "category": pack.get("category") if pack.get("category") in CATEGORIES else "Other",
                "faqs": [], "image_brief": {"description": f"Editorial image related to: {title}", "alt_text": f"Image related to {title}", "style": "documentary, neutral", "caption": ""},
                "uncertainty_notes": ["Draft restates verified facts only; no AI prose was generated."], "used_fact_ids": [f["id"] for f in pack["facts"]]}
