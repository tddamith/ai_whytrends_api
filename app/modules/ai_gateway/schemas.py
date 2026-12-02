from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field

Op = Literal["eq", "ne", "gt", "gte", "lt", "lte", "in", "contains"]


class Filter(BaseModel):
    field: str = Field(max_length=50)
    op: Op
    value: Any


class QueryRequest(BaseModel):
    dataset: str = Field(max_length=50)
    select: Optional[List[str]] = Field(default=None, max_length=20)
    filters: List[Filter] = Field(default_factory=list, max_length=10)
    order_by: Optional[str] = None
    descending: bool = True
    limit: int = Field(default=20, ge=1, le=1000)


class QueryResponse(BaseModel):
    dataset: str
    count: int
    rows: List[Dict[str, Any]]
