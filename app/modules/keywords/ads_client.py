"""Google Ads API KeywordPlanIdeaService client (REST). The ONLY source of search-volume / competition numbers in this project.

  POST https://googleads.googleapis.com/{version}/customers/{customer_id}:generateKeywordIdeas

Nothing is estimated here: a metric is returned exactly as Google sent it, or it is None. Competition is Google's ADVERTISER
(paid-search) competition, not organic/content difficulty. For Google Ads accounts with little or no spend, Google may return
bucketed/approximate volumes. Verify the API version, geo/language constants and your account's access against Google's docs.
"""
import asyncio
import random
import time
from typing import Any, Dict, List, Optional

import httpx

from app.core.config import get_settings

TOKEN_URL = "https://oauth2.googleapis.com/token"
ADS_HOST = "https://googleads.googleapis.com"

# ISO country -> Google Ads geoTargetConstants id (https://developers.google.com/google-ads/api/data/geotargets)
GEO_TARGETS: Dict[str, int] = {"US": 2840, "GB": 2826, "LK": 2144, "IN": 2356, "AU": 2036, "CA": 2124, "DE": 2276, "JP": 2392,
                               "BR": 2076, "SG": 2702, "FR": 2250, "PK": 2586, "AE": 2784}
# language code -> (name, languageConstants id) (https://developers.google.com/google-ads/api/data/codes-formats#languages)
LANGUAGES: Dict[str, tuple] = {"en": ("English", 1000), "de": ("German", 1001), "fr": ("French", 1002), "es": ("Spanish", 1003), "it": ("Italian", 1004),
                               "ja": ("Japanese", 1005), "pt": ("Portuguese", 1014), "ar": ("Arabic", 1019), "hi": ("Hindi", 1023), "ur": ("Urdu", 1041)}
DEFAULT_LANGUAGE = {"US": "en", "GB": "en", "LK": "en", "IN": "en", "AU": "en", "CA": "en", "SG": "en", "AE": "en", "PK": "en", "DE": "de", "FR": "fr", "JP": "ja", "BR": "pt"}
MONTHS = {m: i for i, m in enumerate(["JANUARY", "FEBRUARY", "MARCH", "APRIL", "MAY", "JUNE", "JULY", "AUGUST", "SEPTEMBER", "OCTOBER", "NOVEMBER", "DECEMBER"], start=1)}
COMPETITION = {"LOW", "MEDIUM", "HIGH"}

_transport: Optional[httpx.AsyncBaseTransport] = None   # tests inject a mock
_sleep = asyncio.sleep
_token: Dict[str, Any] = {"value": None, "expires": 0.0}


class AdsError(Exception):
    """`code`: not_configured | auth | access | bad_request | rate_limited | unavailable | invalid_response"""
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def is_configured() -> bool:
    s = get_settings()
    return all([s.google_ads_developer_token, s.google_ads_client_id, s.google_ads_client_secret, s.google_ads_refresh_token, s.google_ads_customer_id])


def _digits(v: str) -> str:
    return "".join(c for c in v if c.isdigit())


def _safe_message(resp: httpx.Response) -> str:
    try:
        err = resp.json().get("error", {})
        msg = str(err.get("message") or err.get("status") or resp.status_code)
    except Exception:  # noqa: BLE001
        msg = f"HTTP {resp.status_code}"
    return msg.replace("\n", " ")[:200]


async def _access_token(client: httpx.AsyncClient) -> str:
    s = get_settings()
    if _token["value"] and _token["expires"] > time.monotonic() + 60:
        return _token["value"]
    r = await client.post(TOKEN_URL, data={"client_id": s.google_ads_client_id, "client_secret": s.google_ads_client_secret,
                                           "refresh_token": s.google_ads_refresh_token, "grant_type": "refresh_token"})
    if r.status_code != 200:
        raise AdsError("auth", f"Google OAuth refused the refresh token ({r.status_code}). Re-authorise and update GOOGLE_ADS_REFRESH_TOKEN.")
    j = r.json()
    if not j.get("access_token"):
        raise AdsError("auth", "Google OAuth returned no access token.")
    _token.update(value=j["access_token"], expires=time.monotonic() + int(j.get("expires_in", 3600)))
    return _token["value"]


def build_request(seeds: List[str], geo: str, language_id: int, page_size: int) -> Dict[str, Any]:
    if geo not in GEO_TARGETS:
        raise AdsError("bad_request", f"Country {geo} has no configured Google geo target.")
    return {"language": f"languageConstants/{language_id}", "geoTargetConstants": [f"geoTargetConstants/{GEO_TARGETS[geo]}"],
            "keywordPlanNetwork": "GOOGLE_SEARCH", "includeAdultKeywords": False, "pageSize": page_size,
            "keywordSeed": {"keywords": seeds[:get_settings().keywords_max_seeds]}}


def _int(v: Any) -> Optional[int]:
    try:
        return int(v) if v is not None and v != "" else None
    except (TypeError, ValueError):
        return None


def parse_idea(item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """One KeywordPlanIdeaService result -> {keyword, metrics|None}. Missing fields stay None; nothing is filled in."""
    text = (item.get("text") or "").strip()
    if not text:
        return None
    m = item.get("keywordIdeaMetrics")
    if not isinstance(m, dict) or not m:
        return {"keyword": text, "metrics": None}
    comp = m.get("competition")
    vols = []
    for v in m.get("monthlySearchVolumes") or []:
        month, year, n = MONTHS.get(str(v.get("month", "")).upper()), _int(v.get("year")), _int(v.get("monthlySearches"))
        if month and year:
            vols.append({"year": year, "month": month, "searches": n})
    vols.sort(key=lambda x: (x["year"], x["month"]))
    return {"keyword": text, "metrics": {
        "avg_monthly_searches": _int(m.get("avgMonthlySearches")),
        "competition": comp if comp in COMPETITION else None,        # UNSPECIFIED / UNKNOWN -> None
        "competition_index": _int(m.get("competitionIndex")),
        "monthly_search_volumes": vols,
        "low_top_of_page_bid_micros": _int(m.get("lowTopOfPageBidMicros")),
        "high_top_of_page_bid_micros": _int(m.get("highTopOfPageBidMicros")),
    }}


async def generate_ideas(seeds: List[str], geo: str, language_id: int) -> List[Dict[str, Any]]:
    """Returns parsed ideas. Raises AdsError. Retries rate limits / 5xx with backoff."""
    s = get_settings()
    if not is_configured():
        raise AdsError("not_configured", "Google Ads API credentials are not configured.")
    if not seeds:
        raise AdsError("bad_request", "No seed keywords.")
    cid = _digits(s.google_ads_customer_id)
    url = f"{ADS_HOST}/{s.google_ads_api_version}/customers/{cid}:generateKeywordIdeas"
    body = build_request(seeds, geo, language_id, min(s.keywords_max_ideas, 1000))
    last: Optional[AdsError] = None
    async with httpx.AsyncClient(timeout=s.google_ads_timeout_seconds, transport=_transport, trust_env=False) as client:
        for attempt in range(1, 4):
            token = await _access_token(client)
            headers = {"Authorization": f"Bearer {token}", "developer-token": s.google_ads_developer_token, "Content-Type": "application/json"}
            if s.google_ads_login_customer_id:
                headers["login-customer-id"] = _digits(s.google_ads_login_customer_id)
            try:
                r = await client.post(url, json=body, headers=headers)
            except httpx.HTTPError as e:
                last = AdsError("unavailable", f"Google Ads API unreachable ({type(e).__name__}).")
            else:
                if r.status_code == 200:
                    try:
                        results = r.json().get("results", [])
                    except ValueError:
                        raise AdsError("invalid_response", "Google Ads returned invalid JSON.")
                    ideas = [i for i in (parse_idea(x) for x in results if isinstance(x, dict)) if i]
                    return ideas
                if r.status_code == 401:
                    _token.update(value=None, expires=0.0)           # token may have been revoked: refresh once more
                    last = AdsError("auth", f"Google Ads rejected the credentials: {_safe_message(r)}")
                    if attempt == 1:
                        continue
                    raise last
                if r.status_code == 403:
                    raise AdsError("access", f"Google Ads denied access (developer token not approved or no access to this account): {_safe_message(r)}")
                if r.status_code == 400:
                    raise AdsError("bad_request", f"Google Ads rejected the request: {_safe_message(r)}")
                last = AdsError("rate_limited" if r.status_code == 429 else "unavailable", f"Google Ads API error {r.status_code}: {_safe_message(r)}")
                if r.status_code not in (429, 500, 502, 503, 504):
                    raise last
            if attempt < 3:
                await _sleep(min(8.0, 1.0 * 2 ** (attempt - 1)) + random.uniform(0, 0.25))
    raise last or AdsError("unavailable", "Google Ads API unavailable.")
