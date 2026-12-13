"""Usage: python -m scripts.import_trend_archive <path/to/trend-archive.json>
Copies the website's local headline archive into MongoDB. Safe to run again: one document per URL."""
import asyncio
import json
import sys
from datetime import datetime, timezone

from pydantic import ValidationError

from app.core.database import close_db, get_db, init_db
from app.modules.headlines.service import HeadlineIn, save_batch


def _at(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc) if ms else None


def parse(archive: dict):
    """(valid headlines, number of rows skipped)."""
    out, skipped = [], 0
    for row in archive.values():
        try:
            item, trend = row["item"], row["trend"]
            out.append(HeadlineIn(
                url=item["url"], title=item["title"][:500], source=item.get("source") or "", image=row.get("image") or "",
                country=row["country"]["code"], keyword=trend["term"][:200], traffic=trend.get("traffic") or 0,
                traffic_label=trend.get("trafficLabel") or "", trend_image=trend.get("image") or "",
                published_at=_at(trend.get("publishedAt")), seen_at=_at(row.get("savedAt"))))
        except (KeyError, TypeError, ValueError, ValidationError):
            skipped += 1
    return out, skipped


async def main(path: str) -> None:
    with open(path, encoding="utf-8") as f:
        items, skipped = parse(json.load(f))
    await init_db()
    new = 0
    for i in range(0, len(items), 50):
        new += await save_batch(get_db(), items[i:i + 50])
    await close_db()
    print(f"{len(items)} headlines saved ({new} new), {skipped} skipped")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    asyncio.run(main(sys.argv[1]))
