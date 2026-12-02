from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional


class CollectorError(Exception):
    """Source failed. `retryable` tells the retry loop whether another attempt can help."""
    def __init__(self, message: str, retryable: bool = False, attempts: int = 1):
        super().__init__(message)
        self.retryable, self.attempts = retryable, attempts


@dataclass
class RawTopic:
    keyword: str
    country: str
    source_key: str
    source_type: str
    source_url: str
    approx_traffic: Optional[int] = None        # lower-bound bucket from the source, NOT exact search volume
    traffic_label: Optional[str] = None
    published_at: Optional[datetime] = None
    news: List[Dict[str, Any]] = field(default_factory=list)
    rank: Optional[int] = None
    image: Optional[str] = None                  # source-supplied picture URL (https only)
    category: Optional[str] = None               # only when the source supplies one
    mentions: Optional[int] = None               # GDELT: number of articles using the phrase
