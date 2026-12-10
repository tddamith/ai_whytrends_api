"""Batch article pipeline: pick strong trending topics, then research -> keywords -> AI draft -> quality check
(-> approve -> publish on a schedule). Talks to the running API over HTTP, so it uses the same rules, scopes and
quality gate as the dashboard. Standard library only.

Usage (from ai_whytrends_api, API running, key with research/keywords/seo scopes):
  python -m scripts.batch_articles                       # dry run: only lists the topics it would use
  python -m scripts.batch_articles --run --count 20      # writes drafts, stops at "pending_review" for an editor
  python -m scripts.batch_articles --run --count 20 --publish --per-day 3   # also approves passing articles and schedules them

Key: env PUBLISH_API_KEY, or the PUBLISH_API_KEY line in ../ai_whytrends_web/.env.local. Never pass it on the command line.
Articles that fail the quality check are left as drafts and listed in the report (scripts/batch_report.json).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

GUIDANCE = ("Write an original explainer for a general reader: what happened, why it is trending now, background that gives context, "
            "what it means or what to watch next. Use only facts from the research. Write in plain, specific language, aim for 600 to 900 words, "
            "and do not copy sentences from the sources.")
SKIP_CATEGORIES = {"other"}          # too vague to write about
SENSITIVE = re.compile(r"\b(death|dies|died|killed|murder|suicide|shooting|attack|abuse|rape|cyanide|lottery|result|winning numbers)\b", re.I)


def load_key() -> str:
    key = os.environ.get("PUBLISH_API_KEY", "")
    env = Path(__file__).resolve().parents[2] / "ai_whytrends_web" / ".env.local"
    if not key and env.exists():
        m = re.search(r"^PUBLISH_API_KEY=([^\s#]+)", env.read_text(), re.M)
        key = m.group(1).strip("\"'") if m else ""
    if not key:
        sys.exit("PUBLISH_API_KEY is not set (environment or ../ai_whytrends_web/.env.local).")
    return key


class Api:
    def __init__(self, base: str, key: str):
        self.base, self.key = base.rstrip("/") + "/api/v1", key

    def call(self, method: str, path: str, body=None, params=None):
        url = f"{self.base}/{path}" + (("?" + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})) if params else "")
        req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None,
                                     headers={"x-api-key": self.key, "content-type": "application/json", "accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            detail = e.read().decode()[:300]
            raise RuntimeError(f"{method} {path} -> {e.code} {detail}") from None


def pick_topics(api: Api, count: int, per_category: int):
    """Most-searched active topics that have at least two news items, spread across categories."""
    items = []
    for page in (1, 2, 3):
        items += api.call("GET", "trends", params={"active_only": "true", "sort": "approx_traffic", "page_size": 100, "page": page})["items"]
    chosen, per = [], {}
    seen = set()
    for t in items:
        cat = (t.get("category") or "other").lower()
        key = t["keyword"].lower()
        if cat in SKIP_CATEGORIES or t.get("news_count", 0) < 2 or key in seen or SENSITIVE.search(t["keyword"]):
            continue
        if per.get(cat, 0) >= per_category:
            continue
        seen.add(key)
        per[cat] = per.get(cat, 0) + 1
        chosen.append(t)
        if len(chosen) >= count:
            break
    return chosen


def wait(fetch, done, what: str, timeout: int = 420, every: int = 6):
    end = time.time() + timeout
    while time.time() < end:
        d = fetch()
        if done(d):
            return d
        time.sleep(every)
    raise RuntimeError(f"timed out waiting for {what}")


def process(api: Api, t: dict, publish: bool, when: datetime | None):
    out = {"topic": t["keyword"], "country": t["country"], "category": t.get("category")}
    r = api.call("POST", f"research/{t['id']}")
    rid = r["research_id"]
    rep = wait(lambda: api.call("GET", f"research/{rid}"), lambda d: d["status"] in ("completed", "partial", "failed", "needs_review", "rejected"), "research")
    out["research"] = rep["status"]
    if rep["status"] != "completed":
        out["skipped"] = f"research {rep['status']} (sensitive or too few readable sources)"
        return out
    api.call("POST", "keywords/research", {"research_id": rid})
    aid = api.call("POST", "seo/generate", {"research_id": rid, "instructions": GUIDANCE})["id"]
    art = wait(lambda: api.call("GET", f"seo/{aid}"), lambda d: (d.get("generation") or {}).get("state") in ("done", "failed"), "article generation")
    out["article_id"] = aid
    if art["generation"]["state"] != "done":
        out["skipped"] = f"generation failed: {art['generation'].get('error')}"
        return out
    q = api.call("POST", f"seo/{aid}/quality-check")
    out.update(headline=(art.get("content") or {}).get("headline"), words=(art.get("content") or {}).get("word_count"), quality_passed=q["passed"], quality_fails=q["fails"],
               failing=[c["label"] for c in q.get("checks", []) if c["status"] == "fail"])
    api.call("POST", f"seo/{aid}/status", {"status": "pending_review"})
    out["state"] = "pending_review"
    if publish and q["passed"] and (out["words"] or 0) >= 400:
        api.call("POST", f"seo/{aid}/status", {"status": "approved", "note": "Passed the automated quality check (batch script)."})
        res = api.call("POST", f"seo/{aid}/publish", {"publish_at": when.isoformat()} if when else {})
        out["state"] = "scheduled" if when else "published"
        out["publish_at"] = when.isoformat() if when else None
        out["slug"] = (res.get("live") or {}).get("slug") or res.get("slug")
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--api", default="http://localhost:8000", help="API base URL")
    ap.add_argument("--count", type=int, default=20)
    ap.add_argument("--per-category", type=int, default=4, help="max topics per category, for variety")
    ap.add_argument("--run", action="store_true", help="really create articles (default: dry run)")
    ap.add_argument("--publish", action="store_true", help="approve passing articles (>=400 words) and publish them")
    ap.add_argument("--per-day", type=int, default=3, help="with --publish: articles per day; the rest are scheduled for later days")
    a = ap.parse_args()

    api = Api(a.api, load_key())
    topics = pick_topics(api, a.count, a.per_category)
    print(f"{len(topics)} topics picked:")
    for t in topics:
        print(f"  [{(t.get('category') or '?'):13}] {t['country']} {t['keyword']}  ({t.get('approx_traffic_label') or '-'}, {t.get('news_count')} news)")
    if not a.run:
        print("\nDry run. Add --run to write drafts (uses your OpenAI key; about 1 research + 1 draft per topic).")
        return
    gap = timedelta(hours=24 / max(1, a.per_day))
    start = datetime.now(timezone.utc) + timedelta(minutes=10)
    report, n_pub = [], 0
    for i, t in enumerate(topics, 1):
        when = (start + gap * n_pub) if a.publish else None
        print(f"[{i}/{len(topics)}] {t['keyword']} ...", flush=True)
        try:
            r = process(api, t, a.publish, when)
        except Exception as e:  # noqa: BLE001 - keep going with the next topic
            r = {"topic": t["keyword"], "error": str(e)[:300]}
        if r.get("state") in ("scheduled", "published"):
            n_pub += 1
        print("   ->", r.get("state") or r.get("skipped") or r.get("error"), r.get("headline") or "", flush=True)
        report.append(r)
        Path(__file__).with_name("batch_report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False))
    ok = sum(1 for r in report if r.get("state"))
    print(f"\nDone: {ok}/{len(report)} drafted ({n_pub} approved and scheduled). Details: scripts/batch_report.json")


if __name__ == "__main__":
    main()
