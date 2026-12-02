import httpx
import pytest

from app.modules.news import safe_fetch as sf
from app.modules.news.safe_fetch import FetchError

PUBLIC = "93.184.216.34"


@pytest.mark.parametrize("url,code", [
    ("file:///etc/passwd", "invalid_url"), ("ftp://example.com/x", "invalid_url"), ("gopher://example.com", "invalid_url"),
    ("javascript:alert(1)", "invalid_url"), ("http://user:pass@example.com/", "invalid_url"), ("https://example.com@evil.test/", "invalid_url"),
    ("http://127.0.0.1/", "blocked_ssrf"), ("http://127.0.0.1:80/admin", "blocked_ssrf"), ("http://localhost/", "blocked_ssrf"),
    ("http://foo.localhost/", "blocked_ssrf"), ("http://[::1]/", "blocked_ssrf"), ("http://0.0.0.0/", "blocked_ssrf"),
    ("http://169.254.169.254/latest/meta-data/", "blocked_ssrf"), ("http://10.0.0.5/", "blocked_ssrf"), ("http://172.16.0.1/", "blocked_ssrf"),
    ("http://192.168.1.1/", "blocked_ssrf"), ("http://100.64.0.1/", "blocked_ssrf"), ("http://[::ffff:127.0.0.1]/", "blocked_ssrf"),
    ("http://[fe80::1]/", "blocked_ssrf"), ("http://[fd00::1]/", "blocked_ssrf"),
    ("http://2130706433/", "blocked_ssrf"), ("http://0x7f000001/", "blocked_ssrf"), ("http://127.1/", "blocked_ssrf"), ("http://017700000001/", "blocked_ssrf"),
    ("http://metadata.internal/", "blocked_ssrf"), ("http://printer.local/", "blocked_ssrf"),
    ("http://example.com:22/", "blocked_ssrf"), ("http://example.com:8080/", "blocked_ssrf"), ("https://example.com:6379/", "blocked_ssrf"),
    ("http://example.com/\r\nHost: evil", "invalid_url"), ("", "invalid_url"), ("http://", "invalid_url"), ("http://exa mple.com", "invalid_url"),
    ("https://example.com/" + "a" * 2100, "invalid_url"), ("http://example.com:99999/", "invalid_url"),
])
def test_dangerous_urls_are_rejected_without_any_network(url, code):
    with pytest.raises(FetchError) as e:
        sf.parse_and_check_url(url)
    assert e.value.code == code


def test_normal_urls_pass():
    assert sf.parse_and_check_url("https://www.example.com/news/a?x=1") == ("https", "www.example.com", 443)
    assert sf.parse_and_check_url("http://example.com/")[2] == 80


def make_resolver(mapping):
    async def r(host, port):
        return mapping[host]
    return r


async def test_hostname_resolving_to_private_address_is_blocked(monkeypatch):
    monkeypatch.setattr(sf, "_resolver", make_resolver({"evil.test": ["10.0.0.1"], "mixed.test": [PUBLIC, "127.0.0.1"], "meta.test": ["169.254.169.254"],
                                                         "v6.test": ["::1"], "ok.test": [PUBLIC]}))
    for host in ("evil.test", "mixed.test", "meta.test", "v6.test"):        # ANY non-public answer blocks the host (DNS rebinding / split-horizon)
        with pytest.raises(FetchError) as e:
            await sf.resolve_public(host, 443)
        assert e.value.code == "blocked_ssrf", host
    assert await sf.resolve_public("ok.test", 443) == [PUBLIC]


def web(routes, seen=None):
    """routes: {(host, path): (status, headers, body)}. Records every (host_header, ip, path) the transport saw."""
    def handler(req: httpx.Request):
        host = req.headers["host"].split(":")[0]
        if seen is not None:
            seen.append((host, req.url.host, req.url.path, req.extensions.get("sni_hostname")))
        hit = routes.get((host, req.url.path))
        if hit is None:
            return httpx.Response(404)
        status, headers, body = hit
        return httpx.Response(status, headers=headers, content=body)
    return httpx.MockTransport(handler)


HTML = {"content-type": "text/html; charset=utf-8"}


@pytest.fixture
def net(monkeypatch):
    mapping = {"news.test": [PUBLIC], "other.test": ["93.184.216.35"], "evil.test": ["10.0.0.1"], "big.test": [PUBLIC]}
    monkeypatch.setattr(sf, "_resolver", make_resolver(mapping))
    return mapping


async def test_connection_is_pinned_to_validated_ip_with_original_host_and_sni(net, monkeypatch):
    seen = []
    monkeypatch.setattr(sf, "_transport", web({("news.test", "/robots.txt"): (404, {}, b""), ("news.test", "/a"): (200, HTML, b"<html>hi</html>")}, seen))
    r = await sf.fetch_page("https://news.test/a")
    assert r.status == 200 and r.body == b"<html>hi</html>"
    page = [s for s in seen if s[2] == "/a"][0]
    assert page == ("news.test", PUBLIC, "/a", "news.test")          # request went to the IP; Host + SNI keep the real name


async def test_redirect_to_private_ip_literal_is_blocked(net, monkeypatch):
    monkeypatch.setattr(sf, "_transport", web({("news.test", "/robots.txt"): (404, {}, b""),
                                                ("news.test", "/go"): (302, {"location": "http://169.254.169.254/latest/meta-data/"}, b"")}))
    with pytest.raises(FetchError) as e:
        await sf.fetch_page("https://news.test/go")
    assert e.value.code == "blocked_ssrf"


async def test_redirect_to_host_resolving_private_is_blocked(net, monkeypatch):
    seen = []
    monkeypatch.setattr(sf, "_transport", web({("news.test", "/robots.txt"): (404, {}, b""),
                                                ("news.test", "/go"): (301, {"location": "https://evil.test/secret"}, b"")}, seen))
    with pytest.raises(FetchError) as e:
        await sf.fetch_page("https://news.test/go")
    assert e.value.code == "blocked_ssrf" and not any(s[0] == "evil.test" for s in seen)   # never even contacted


async def test_redirect_loop_and_relative_redirect(net, monkeypatch):
    monkeypatch.setattr(sf, "_transport", web({("news.test", "/robots.txt"): (404, {}, b""), ("news.test", "/loop"): (302, {"location": "/loop"}, b""),
                                                ("news.test", "/r"): (302, {"location": "/final"}, b""), ("news.test", "/final"): (200, HTML, b"<html>ok</html>")}))
    with pytest.raises(FetchError) as e:
        await sf.fetch_page("https://news.test/loop")
    assert e.value.code == "too_many_redirects"
    r = await sf.fetch_page("https://news.test/r")
    assert r.final_url == "https://news.test/final" and r.redirects == ["https://news.test/r"]


async def test_size_cap_type_and_status_handling(net, monkeypatch):
    monkeypatch.setattr(sf, "_transport", web({
        ("news.test", "/robots.txt"): (404, {}, b""),
        ("news.test", "/big"): (200, HTML, b"x" * (3 * 1024 * 1024)),
        ("news.test", "/pdf"): (200, {"content-type": "application/pdf"}, b"%PDF"),
        ("news.test", "/paywall"): (402, {}, b""), ("news.test", "/forbidden"): (403, {}, b""), ("news.test", "/err"): (500, {}, b""),
    }))
    for path, code in (("/big", "too_large"), ("/pdf", "unsupported_type"), ("/paywall", "access_denied"), ("/forbidden", "access_denied"),
                       ("/missing", "not_found"), ("/err", "http_error")):
        with pytest.raises(FetchError) as e:
            await sf.fetch_page(f"https://news.test{path}")
        assert e.value.code == code, path


ROBOTS = b"User-agent: *\nDisallow: /private/\n\nUser-agent: WhyTrendsResearchBot\nDisallow: /nobots/\nAllow: /\n"


async def test_robots_txt_is_respected(net, monkeypatch):
    seen = []
    monkeypatch.setattr(sf, "_transport", web({("news.test", "/robots.txt"): (200, {"content-type": "text/plain"}, ROBOTS),
                                                ("news.test", "/nobots/x"): (200, HTML, b"<html>secret</html>"),
                                                ("news.test", "/ok"): (200, HTML, b"<html>fine</html>")}, seen))
    with pytest.raises(FetchError) as e:
        await sf.fetch_page("https://news.test/nobots/x")
    assert e.value.code == "blocked_robots" and not any(s[2] == "/nobots/x" for s in seen)   # page itself never requested
    assert (await sf.fetch_page("https://news.test/ok")).status == 200


@pytest.mark.parametrize("robots_status,expected", [(404, "ok"), (410, "ok"), (500, "blocked_robots"), (403, "blocked_robots"), (401, "blocked_robots")])
async def test_robots_failure_modes(net, monkeypatch, robots_status, expected):
    monkeypatch.setattr(sf, "_transport", web({("news.test", "/robots.txt"): (robots_status, {}, b""), ("news.test", "/a"): (200, HTML, b"<html>x</html>")}))
    if expected == "ok":
        assert (await sf.fetch_page("https://news.test/a")).status == 200
    else:
        with pytest.raises(FetchError) as e:
            await sf.fetch_page("https://news.test/a")
        assert e.value.code == expected


async def test_redirect_target_robots_is_checked_before_fetching_it(net, monkeypatch):
    seen = []
    monkeypatch.setattr(sf, "_transport", web({
        ("news.test", "/robots.txt"): (404, {}, b""), ("news.test", "/go"): (302, {"location": "https://other.test/page"}, b""),
        ("other.test", "/robots.txt"): (200, {"content-type": "text/plain"}, b"User-agent: *\nDisallow: /\n"),
        ("other.test", "/page"): (200, HTML, b"<html>x</html>")}, seen))
    with pytest.raises(FetchError) as e:
        await sf.fetch_page("https://news.test/go")
    assert e.value.code == "blocked_robots" and not any(s[0] == "other.test" and s[2] == "/page" for s in seen)


async def test_robots_fetch_is_itself_ssrf_checked(net, monkeypatch):
    seen = []
    monkeypatch.setattr(sf, "_transport", web({("news.test", "/robots.txt"): (302, {"location": "http://10.0.0.1/robots.txt"}, b"")}, seen))
    with pytest.raises(FetchError) as e:
        await sf.fetch_page("https://news.test/a")
    assert e.value.code == "blocked_ssrf"
