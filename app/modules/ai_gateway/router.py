from typing import Dict

from fastapi import APIRouter, Depends

from app.core.database import get_db
from app.modules.ai_gateway.policy import DATASETS
from app.modules.ai_gateway.schemas import QueryRequest, QueryResponse
from app.modules.ai_gateway.service import run_query
from app.modules.auth.dependencies import rate_limited
from app.modules.auth.schemas import Principal

router = APIRouter(prefix="/ai/v1", tags=["ai-gateway"])


@router.get("/datasets")
async def list_datasets(who: Principal = Depends(rate_limited)) -> Dict[str, dict]:
    """Schema discovery for AI agents: only datasets this key may read."""
    return {
        name: {"columns": sorted(p.columns), "filterable": sorted(p.filterable),
               "sortable": sorted(p.sortable), "max_rows": p.max_rows}
        for name, p in DATASETS.items() if p.scope in who.scopes
    }


@router.post("/query", response_model=QueryResponse)
async def query(req: QueryRequest, who: Principal = Depends(rate_limited), db=Depends(get_db)):
    return await run_query(req, who, db)
