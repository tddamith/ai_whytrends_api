from typing import List, Optional

from pydantic import BaseModel, Field, model_validator

HEX24 = r"^[a-f0-9]{24}$"


class SeedNews(BaseModel):
    title: Optional[str] = Field(default=None, max_length=300)
    url: str = Field(max_length=2048)
    source: Optional[str] = Field(default=None, max_length=200)


class DiscoverRequest(BaseModel):
    """Either a collected trend (`trend_id`) or the inline shape {geo, title, approx_traffic, news[]}."""
    trend_id: Optional[str] = Field(default=None, pattern=HEX24)
    geo: Optional[str] = Field(default=None, pattern=r"^[A-Za-z]{2}$")
    title: Optional[str] = Field(default=None, min_length=1, max_length=200)
    approx_traffic: Optional[int] = Field(default=None, ge=0)
    news: List[SeedNews] = Field(default_factory=list, max_length=20)
    use_gdelt: bool = True

    @model_validator(mode="after")
    def _need_input(self):
        if not self.trend_id and not (self.geo and self.title):
            raise ValueError("provide trend_id, or geo + title (+ news)")
        return self


class ExtractRequest(BaseModel):
    url: str = Field(min_length=8, max_length=2048)
