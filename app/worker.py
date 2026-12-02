"""Background worker: `python -m app.worker`. Runs the collection scheduler as its own process."""
import asyncio
import logging

from app.core.database import close_db, get_db, init_db
from app.core.redis import close_redis
from app.modules.collector.scheduler import run_forever


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    await init_db()
    try:
        await run_forever(get_db())
    finally:
        await close_redis()
        await close_db()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
