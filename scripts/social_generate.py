"""Write the social post for one article or trending headline.

    python -m scripts.social_generate <id> --dry-run     # prints the JSON and the card path; saves nothing, never posts
    python -m scripts.social_generate <id>               # saves it like the admin's "Generate" (never posts unless AUTO_POST_FACEBOOK
                                                         # and this was a publish job, which a manual run is not)
    python -m scripts.social_generate --list             # ids to try
"""
import argparse
import asyncio
import json
import logging
import sys

from app.core.database import HEADLINES, SEO_ARTICLES, close_db, get_db, init_db
from app.core.redis import close_redis
from app.modules.social_posts import card, claude, service


async def run(args) -> int:
    if args.list:
        db = get_db()
        for d in await db[SEO_ARTICLES].find({"publication.state": "published"}).sort("updated_at", -1).limit(5).to_list(length=5):
            print(d["_id"], "article ", d["live"]["content"]["headline"])
        for d in await db[HEADLINES].find({}).sort("last_seen", -1).limit(8).to_list(length=8):
            print(d["_id"], "headline", d["title"])
        return 0
    db = get_db()
    article = await service.load_article(db, args.id)
    if article is None:
        print("No article or headline with that id.", file=sys.stderr)
        return 1
    if not args.dry_run:
        await service.enqueue(db, args.id, "manual")
        job = await service.claim(db, args.id)
        if job:
            await service.process(db, job)
        print(json.dumps(service.view(await service.get(db, args.id)), indent=2, default=str, ensure_ascii=False))
        return 0
    try:
        made = await claude.generate_social_post(article)
    except claude.ClaudeError as e:
        print(f"Claude: {e}", file=sys.stderr)
        return 1
    print(json.dumps({"article": article["title"], "url": article["url"], **made["post"]}, indent=2, ensure_ascii=False))
    for c in made["calls"]:
        print(f"model={c['model']} input_tokens={c['input_tokens']} output_tokens={c['output_tokens']} request_id={c['request_id']}")
    try:
        saved = await card.render(article, made["post"], args.render_url)
        print(f"card: {saved['path']}\nurl:  {saved['url']}")
    except card.CardError as e:
        print(f"Card: {e}", file=sys.stderr)
        return 1
    return 0


async def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("id", nargs="?")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--list", action="store_true")
    p.add_argument("--render-url", default="", help="card renderer to use, e.g. http://localhost:3000/api/og-card")
    args = p.parse_args()
    if not args.list and not args.id:
        p.error("give an article id, or --list")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if not (args.dry_run or args.list):     # a dry run writes nothing, not even indexes
        await init_db()
    try:
        return await run(args)
    finally:
        await close_redis()
        await close_db()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
