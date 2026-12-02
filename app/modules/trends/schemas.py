from typing import List, Optional

from pydantic import BaseModel, Field

TRAFFIC_NOTE = ("approx_traffic is a lower-bound bucket reported by the source (e.g. '2,000+'), "
                "not an exact search volume. Metrics are per country.")
CATEGORIES = ["sports", "politics", "business", "technology", "entertainment", "health", "science", "other"]


class CollectRequest(BaseModel):
    countries: Optional[List[str]] = Field(default=None, max_length=50)
    sources: Optional[List[str]] = Field(default=None, max_length=20)
