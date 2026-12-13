"""Write side of the saved headlines; they are read back at GET /api/public/v1/headlines/{id}.
Called by the website's server only. No per-key rate limit: all its requests share one key."""
from typing import List

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from app.core.database import get_db
from app.modules.auth.dependencies import require_scope
from app.modules.auth.schemas import Principal
from app.modules.headlines.service import HeadlineIn, save_batch

router = APIRouter(prefix="/api/v1/headlines", tags=["headlines"])


class Batch(BaseModel):
    items: List[HeadlineIn] = Field(..., min_length=1, max_length=50)


@router.post("")
async def save(batch: Batch, _: Principal = Depends(require_scope("news:discover")), db=Depends(get_db)):
    """Saves up to 50 headlines (safe to repeat: one document per URL)."""
    return {"received": len(batch.items), "new": await save_batch(db, batch.items)}
