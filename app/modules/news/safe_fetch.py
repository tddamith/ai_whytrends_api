"""SSRF-safe, robots.txt-respecting, polite page fetcher. It is the ONLY way research code touches the network for article URLs.

Defences (each one is covered by tests):
  * http/https only, no userinfo, allow-listed ports, length cap, IDNA-normalised host
  * DNS is resolved by us; EVERY returned address must be globally routable (blocks private, loopback, link-local incl.
    169.254.169.254 cloud metadata, CGNAT, multicast, reserved, unspecified, IPv4-mapped IPv6)
  * the connection is pinned to the validated IP (Host header + TLS SNI/cert check keep the original hostname),
    so a DNS-rebinding answer between "check" and "connect" cannot redirect us inside
  * redirects are followed manually (limited) and every hop is re-validated
  * hard timeout, streamed size cap, content-type allow-list, no cookies, no credentials
  * robots.txt is honoured (unreachable or 401/403 robots => treated as disallowed); we identify ourselves honestly
"""
import asyncio
import ipaddress
import socket
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from app.core.config import get_settings

ALLOWED_TYPES = ("text/html", "application/xhtml+xml", "text/plain")
MAX_URL_LEN = 2048
_transport: Optional[httpx.AsyncBaseTransport] = None   # tests inject a mock transport
_resolver = None                                          # tests inject a fake resolver: async (host, port) -> [ip,...]
_sleep = asyncio.sleep


class FetchError(Exception):
    """`code` is a stable machine reason: blocked_ssrf, blocked_robots, access_denied, not_found, too_large, unsupported_type, http_error, timeout, invalid_url, too_many_redirects."""
    def __init__(self, code: str, message: str = "", status: Optional[int] = None):
        super().__init__(message or code)
        self.code, self.status = code, status


@dataclass
class FetchResult:
    url: str
    final_url: str
    status: int
    body: bytes
    content_type: str
    headers: Dict[str, str] = field(default_factory=dict)
    redirects: List[str] = field(default_factory=list)


# ------------------------------------------------------------------ URL / IP validation
def is_public_ip(ip: "ipaddress._BaseAddress") -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip.sixtofour is not None or ip.teredo is not None:
            return False          # tunnelled addresses can embed private IPv4s
    return bool(ip.is_global and not ip.is_multicast)


def parse_and_check_url(url: str) -> Tuple[str, str, int]:
    """Returns (scheme, host, port) or raises FetchError(invalid_url|blocked_ssrf). No network access."""
    if not isinstance(url, str) or not url or len(url) > MAX_URL_LEN or any(c in url for c in "\r\n\t\x00 "):
        raise FetchError("invalid_url", "URL empty, too long, or contains whitespace/control characters")
    try:
        u = urlsplit(url)
        port = u.port
    except ValueError:
        raise FetchError("invalid_url", "malformed URL")
    if u.scheme not in ("http", "https"):
        raise FetchError("invalid_url", "only http and https are allowed")
    if u.username is not None or u.password is not None or "@" in (u.netloc or ""):
        raise FetchError("invalid_url", "credentials in URL are not allowed")
    host = (u.hostname or "").rstrip(".").lower()
    if not host:
        raise FetchError("invalid_url", "missing host")
    port = port or (443 if u.scheme == "https" else 80)
    if port not in get_settings().fetch_allowed_ports:
        raise FetchError("blocked_ssrf", f"port {port} is not allowed")
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal", ".lan", ".home", ".corp")):
        raise FetchError("blocked_ssrf", "internal hostname")
    try:                                        # IP literal (also catches decimal/hex forms normalised by urlsplit? no: handled below)
        ip = ipaddress.ip_address(host)
        if not is_public_ip(ip):
            raise FetchError("blocked_ssrf", "non-public IP address")
    except ValueError:
        if host.isdigit() or host.startswith("0x") or (host.replace(".", "").isdigit() and host.count(".") < 3):
            raise FetchError("blocked_ssrf", "numeric host form is not allowed")   # 2130706433, 0x7f000001, 127.1
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            raise FetchError("invalid_url", "invalid hostname")
    return u.scheme, host, port


async def resolve_public(host: str, port: int) -> List[str]:
    """Resolve and require every address to be public. Returns the addresses (IP literals resolve to themselves)."""
    try:
        return [str(ipaddress.ip_address(host))] if is_public_ip(ipaddress.ip_address(host)) else _raise_ssrf()
    except ValueError:
        pass
    if _resolver is not None:
        addrs = await _resolver(host, port)
    else:
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except socket.gaierror:
            raise FetchError("http_error", "DNS lookup failed")
        addrs = list(dict.fromkeys(i[4][0] for i in infos))
    if not addrs:
        raise FetchError("http_error", "DNS returned no addresses")
    for a in addrs:
        try:
            ok = is_public_ip(ipaddress.ip_address(a.split("%")[0]))
        except ValueError:
            ok = False
        if not ok:
            raise FetchError("blocked_ssrf", "host resolves to a non-public address")   # ANY bad address blocks the host
    return addrs


def _raise_ssrf():
    raise FetchError("blocked_ssrf", "non-public IP address")


# ------------------------------------------------------------------ politeness
_host_locks: Dict[str, asyncio.Lock] = {}
_host_last: Dict[str, float] = {}
_sem_state = {"loop": None, "sem": None}


def _semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    if _sem_state["loop"] is not loop:          # per-loop (see the GDELT lock bug on py<3.10)
        _sem_state["loop"], _sem_state["sem"] = loop, asyncio.Semaphore(get_settings().fetch_concurrency)
    return _sem_state["sem"]  # type: ignore[return-value]


async def _polite(host: str, extra_delay: float = 0.0) -> None:
    delay = max(get_settings().fetch_host_delay_seconds, extra_delay)
    lock = _host_locks.setdefault(f"{id(asyncio.get_running_loop())}:{host}", asyncio.Lock())
    async with lock:
        wait = delay - (time.monotonic() - _host_last.get(host, 0.0))
        if wait > 0:
            await _sleep(wait)
        _host_last[host] = time.monotonic()


# ------------------------------------------------------------------ one validated request
async def _request(url: str, *, max_bytes: int, accept_types: Tuple[str, ...], extra_delay: float = 0.0, check_robots: bool = False) -> FetchResult:
    s = get_settings()
    current, redirects = url, []
    for _hop in range(s.fetch_max_redirects + 1):
        scheme, host, port = parse_and_check_url(current)
        addrs = await resolve_public(host, port)
        ip = addrs[0]
        if check_robots:                      # robots.txt is consulted for EVERY hop, before anything is requested from it
            allowed, crawl_delay = await robots_allows(current)
            if not allowed:
                raise FetchError("blocked_robots", "disallowed by robots.txt")
            extra_delay = max(extra_delay, crawl_delay)
        await _polite(host, extra_delay)
        netloc_ip = f"[{ip}]" if ":" in ip else ip
        default = (scheme == "https" and port == 443) or (scheme == "http" and port == 80)
        pinned = f"{scheme}://{netloc_ip}{'' if default else f':{port}'}{_path_of(current)}"
        host_header = host if default else f"{host}:{port}"
        headers = {"Host": host_header, "User-Agent": s.research_user_agent, "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.1",
                   "Accept-Encoding": "gzip, deflate"}
        ext = {"sni_hostname": host} if scheme == "https" else {}
        try:
            async with httpx.AsyncClient(timeout=s.fetch_timeout_seconds, transport=_transport, follow_redirects=False, trust_env=False) as c:
                async with c.stream("GET", pinned, headers=headers, extensions=ext) as r:
                    if r.status_code in (301, 302, 303, 307, 308):
                        loc = r.headers.get("location")
                        if not loc:
                            raise FetchError("http_error", "redirect without Location", r.status_code)
                        redirects.append(current)
                        current = urljoin(current, loc)       # next loop iteration re-validates the new URL completely
                        continue
                    if r.status_code in (401, 402, 403, 451):
                        raise FetchError("access_denied", f"HTTP {r.status_code}", r.status_code)
                    if r.status_code in (404, 410):
                        raise FetchError("not_found", f"HTTP {r.status_code}", r.status_code)
                    if r.status_code != 200:
                        raise FetchError("http_error", f"HTTP {r.status_code}", r.status_code)
                    ctype = r.headers.get("content-type", "").split(";")[0].strip().lower()
                    if accept_types and ctype not in accept_types:
                        raise FetchError("unsupported_type", f"content-type {ctype or 'missing'}")
                    declared = r.headers.get("content-length")
                    if declared and declared.isdigit() and int(declared) > max_bytes:
                        raise FetchError("too_large", "response exceeds size limit")
                    buf = bytearray()
                    async for chunk in r.aiter_bytes():
                        buf += chunk
                        if len(buf) > max_bytes:
                            raise FetchError("too_large", "response exceeds size limit")
                    return FetchResult(url, current, 200, bytes(buf), ctype, {k.lower(): v for k, v in r.headers.items()}, redirects)
        except FetchError:
            raise
        except httpx.TimeoutException:
            raise FetchError("timeout", "request timed out")
        except httpx.HTTPError as e:
            raise FetchError("http_error", type(e).__name__)
    raise FetchError("too_many_redirects", f"more than {s.fetch_max_redirects} redirects")


def _path_of(url: str) -> str:
    u = urlsplit(url)
    return (u.path or "/") + (f"?{u.query}" if u.query else "")


# ------------------------------------------------------------------ robots.txt
_robots: Dict[str, Tuple[float, Optional[RobotFileParser], bool]] = {}   # host -> (expires, parser, allow_all)


async def robots_allows(url: str) -> Tuple[bool, float]:
    """(allowed, crawl_delay). robots.txt is fetched through the same SSRF-safe path."""
    s = get_settings()
    scheme, host, port = parse_and_check_url(url)
    key = f"{scheme}://{host}:{port}"
    hit = _robots.get(key)
    if hit is None or hit[0] < time.monotonic():
        parser, allow_all, ttl = None, False, 300                      # default for failures: disallow, retry in 5 min
        try:
            res = await _request(f"{scheme}://{host}{'' if port in (80, 443) else f':{port}'}/robots.txt", max_bytes=512 * 1024,
                                 accept_types=("text/plain", "text/html", "application/octet-stream", ""))
            parser = RobotFileParser()
            parser.parse(res.body.decode("utf-8", "replace").splitlines())
            ttl = s.robots_cache_seconds
        except FetchError as e:
            if e.code == "not_found":
                allow_all, ttl = True, s.robots_cache_seconds             # no robots.txt => everything allowed
            elif e.code == "blocked_ssrf":
                raise
            # 401/403, 5xx, timeouts, odd types => conservative: disallow
        hit = _robots[key] = (time.monotonic() + ttl, parser, allow_all)
    _, parser, allow_all = hit
    if allow_all:
        return True, 0.0
    if parser is None:
        return False, 0.0
    ua = s.research_user_agent.split("/")[0]
    delay = parser.crawl_delay(ua) or 0.0
    return parser.can_fetch(ua, url), min(float(delay), 10.0)


async def fetch_page(url: str) -> FetchResult:
    """Fetch an article page: URL validation -> robots.txt -> SSRF-safe GET. Raises FetchError with a stable `code`."""
    s = get_settings()
    parse_and_check_url(url)
    async with _semaphore():
        return await _request(url, max_bytes=s.fetch_max_bytes, accept_types=ALLOWED_TYPES, check_robots=True)
