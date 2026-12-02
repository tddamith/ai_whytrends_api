"""Per-key sliding-window rate limit. In-memory: swap for Redis when running >1 worker."""
import time
from collections import defaultdict, deque
from typing import Deque, Dict

from fastapi import HTTPException, status

from app.core.config import get_settings


class RateLimiter:
    def __init__(self) -> None:
        self.hits: Dict[str, Deque[float]] = defaultdict(deque)

    def check(self, key_id: str) -> None:
        limit = get_settings().rate_limit_per_minute
        now, q = time.monotonic(), self.hits[key_id]
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= limit:
            raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Rate limit exceeded",
                                headers={"Retry-After": "60"})
        q.append(now)


limiter = RateLimiter()
