from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.router import api_router
from app.core.config import get_settings
from app.core.database import close_db, init_db
from app.core.middleware import register_middleware
from app.core.redis import close_redis


@asynccontextmanager
async def lifespan(_: FastAPI):
    await init_db()
    scheduler = None
    if get_settings().enable_scheduler:  # dev convenience; in production run `python -m app.worker`
        import asyncio
        from app.core.database import get_db
        from app.modules.collector.scheduler import run_forever
        scheduler = asyncio.create_task(run_forever(get_db()))
    yield
    if scheduler:
        scheduler.cancel()
    await close_redis()
    await close_db()


def create_app() -> FastAPI:
    s = get_settings()
    app = FastAPI(
        title="WhyTrends AI API", lifespan=lifespan,
        docs_url="/docs" if s.expose_docs else None,
        redoc_url=None, openapi_url="/openapi.json" if s.expose_docs else None,
    )
    register_middleware(app)
    app.include_router(api_router)
    return app


app = create_app()
