"""Registrable-domain approximation (no network, no public-suffix download). Good enough to group 'news.bbc.co.uk' with 'bbc.co.uk'."""
from urllib.parse import urlsplit

_SLD = {"co", "com", "org", "net", "gov", "ac", "edu", "ne", "or", "go"}


def registrable_domain(host_or_url: str) -> str:
    host = (urlsplit(host_or_url).hostname if "://" in host_or_url else host_or_url) or ""
    host = host.lower().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    parts = host.split(".")
    if len(parts) >= 3 and len(parts[-1]) == 2 and parts[-2] in _SLD:   # bbc.co.uk, abc.net.au, nhk.or.jp
        return ".".join(parts[-3:])
    return ".".join(parts[-2:]) if len(parts) >= 2 else host
