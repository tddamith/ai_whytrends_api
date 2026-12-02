from typing import List, Optional

from pydantic import BaseModel, Field

HEX24 = r"^[a-f0-9]{24}$"


class ResearchRequest(BaseModel):
    research_id: str = Field(pattern=HEX24)
    geo: Optional[str] = Field(default=None, pattern=r"^[A-Za-z]{2}$")
    language: Optional[str] = Field(default=None, pattern=r"^[a-z]{2}$")
    language_id: Optional[int] = Field(default=None, ge=1000, le=9999)     # override when the language is not in the built-in table
    include_rss_fallback: bool = True
    extra_seeds: List[str] = Field(default_factory=list, max_length=10)


class SelectionRequest(BaseModel):
    role: str = Field(pattern="^(primary|secondary|none)$")
