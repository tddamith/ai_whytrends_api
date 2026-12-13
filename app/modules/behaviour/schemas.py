from typing import List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

# A random id the website makes for a browser. The pattern has no "@" or ".", so an email or IP cannot be sent as one.
VISITOR_PATTERN = r"^[A-Za-z0-9_-]{16,64}$"


class EventIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    visitor_id: str = Field(pattern=VISITOR_PATTERN)
    type: Literal["view", "read", "click", "share", "search"]
    key: Optional[str] = Field(None, pattern=r"^[a-z0-9][a-z0-9-]{0,199}$", description="article key, as used by /api/v1/views")
    query: Optional[str] = Field(None, min_length=1, max_length=100, description="what was searched for (type=search)")
    category: Optional[str] = Field(None, pattern=r"^[a-z0-9-]{1,40}$")
    country: Optional[str] = Field(None, pattern=r"^[A-Za-z]{2}$", description="country the story is about, not where the visitor is")
    seconds: Optional[int] = Field(None, ge=0, le=3600, description="time spent reading (type=read)")

    @model_validator(mode="after")
    def required_by_type(self):
        if self.type == "search" and not (self.query and self.query.strip()):
            raise ValueError("a search event needs `query`")
        if self.type != "search" and not self.key:
            raise ValueError(f"a {self.type} event needs `key`")
        return self


class EventsIn(BaseModel):
    events: List[EventIn] = Field(min_length=1, max_length=50)
