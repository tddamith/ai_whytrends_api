from fastapi import APIRouter, Depends, Query

from app.core.database import get_db
from app.modules.auth.dependencies import rate_limited_scope
from app.modules.auth.schemas import Principal
from app.modules.trending import service

router = APIRouter(prefix="/ai/v1/trending", tags=["trending"])


@router.get("/{geo}")
async def trending_now(geo: str, refresh: bool = Query(False),
                       who: Principal = Depends(rate_limited_scope("ai:read:trending")),
                       db=Depends(get_db)):
    """Google Trends 'Trending Now' for a country (ISO code, e.g. US, LK, GB)."""
    return await service.get_trending(geo, db, refresh=refresh)
