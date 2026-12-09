"""HTTP fetch with bounded retries, exponential backoff + jitter, Retry-After support and a size cap."""
import asyncio
import random
from typing import Optional, Tuple

import httpx

from app.core.config import get_settings
from app.modules.collector.models import CollectorError

MAX_BYTES = 5 * 1024 * 1024
RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504}
_transport: Optional[httpx.AsyncBaseTransport] = None  # tests inject a mock
_sleep = asyncio.sleep                                    # tests patch to run instantly


async def fetch_bytes(url: str, params: Optional[dict] = None, *, timeout: Optional[float] = None,
                      validator=None, headers: Optional[dict] = None) -> Tuple[bytes, int]:
    """Returns (body, attempts). `validator(body)` may raise ValueError for 200-with-garbage (GDELT rate-limit text)."""
    s = get_settings()
    attempts = max(1, s.retry_attempts)
    last = "unknown error"
    for attempt in range(1, attempts + 1):
        delay = s.retry_base_delay_seconds * (2 ** (attempt - 1)) + random.uniform(0, 0.25)
        try:
            async with httpx.AsyncClient(timeout=timeout or s.http_timeout_seconds, transport=_transport,
                                         follow_redirects=False,
                                         headers={"User-Agent": "Mozilla/5.0 (compatible; WhyTrendsBot/1.0)", **(headers or {})}) as c:
                async with c.stream("GET", url, params=params) as r:
                    if r.status_code in RETRY_STATUS:
                        last = f"HTTP {r.status_code}"
                        ra = r.headers.get("retry-after")
                        if ra and ra.isdigit():
                            delay = max(delay, min(int(ra), 60))
                    elif r.status_code != 200:
                        raise CollectorError(f"HTTP {r.status_code}", retryable=False, attempts=attempt)
                    else:
                        buf = bytearray()
                        async for chunk in r.aiter_bytes():
                            buf += chunk
                            if len(buf) > MAX_BYTES:
                                raise CollectorError("response too large", retryable=False, attempts=attempt)
                        body = bytes(buf)
                        if validator:
                            try:
                                validator(body)
                            except ValueError as e:
                                last = str(e)
                                body = None  # type: ignore[assignment]
                        if body is not None:
                            return body, attempt
        except CollectorError:
            raise
        except (httpx.TimeoutException, httpx.TransportError) as e:
            last = f"{type(e).__name__}: {e}"[:200]
        if attempt < attempts:
            await _sleep(delay)
    raise CollectorError(f"failed after {attempts} attempts: {last}", retryable=True, attempts=attempts)
