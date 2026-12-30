"""SSRF guard for /research_url: schemes, private/metadata IPs, DNS, redirects, size cap."""
import asyncio

import httpx
import pytest

from features import url_research as ur
from features.url_research import UnsafeURLError, validate_public_url

PUBLIC_IP = "93.184.216.34"
DNS = {"example.com": [PUBLIC_IP], "news.example.com": [PUBLIC_IP],
       "evil.example.com": ["192.168.1.5"], "mixed.example.com": [PUBLIC_IP, "10.0.0.7"],
       "meta.example.com": ["169.254.169.254"]}


@pytest.fixture(autouse=True)
def fake_dns(monkeypatch):
    def resolve(host):
        if host not in DNS:
            raise OSError("NXDOMAIN")
        return DNS[host]
    monkeypatch.setattr(ur, "resolve_host", resolve)


@pytest.mark.parametrize("url", [
    "ftp://example.com/file", "file:///etc/passwd", "gopher://example.com/", "javascript:alert(1)",
    "http://127.0.0.1/", "http://localhost/", "http://10.0.0.1/", "http://172.16.0.1/",
    "http://192.168.0.10/", "http://169.254.169.254/latest/meta-data/", "http://[::1]/",
    "http://[::ffff:127.0.0.1]/", "http://0.0.0.0/", "http://100.64.0.1/",
    "http://evil.example.com/", "http://mixed.example.com/", "http://meta.example.com/",
    "http://example.com:8080/", "http://user:pass@example.com/", "http:///nohost",
    "http://does-not-exist.example/",
])
def test_blocked_urls(url):
    with pytest.raises(UnsafeURLError):
        validate_public_url(url)


@pytest.mark.parametrize("url", ["https://example.com/a?b=1", "http://news.example.com/x",
                                 f"http://{PUBLIC_IP}/", "https://example.com:443/"])
def test_allowed_urls(url):
    assert validate_public_url(url) == url


def _client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_redirect_to_private_address_is_blocked():
    def handler(req):
        if req.url.host == "example.com":
            return httpx.Response(302, headers={"location": "http://169.254.169.254/latest/meta-data/"})
        raise AssertionError(f"must not be fetched: {req.url}")

    async def run():
        async with _client(handler) as c:
            await ur.safe_get(c, "https://example.com/start")
    with pytest.raises(UnsafeURLError):
        asyncio.run(run())


def test_relative_redirect_to_private_host_via_dns_is_blocked():
    def handler(req):
        return httpx.Response(301, headers={"location": "http://evil.example.com/admin"})

    async def run():
        async with _client(handler) as c:
            await ur.safe_get(c, "https://example.com/")
    with pytest.raises(UnsafeURLError):
        asyncio.run(run())


def test_redirect_limit():
    def handler(req):
        n = int(req.url.params.get("n", "0"))
        return httpx.Response(302, headers={"location": f"https://example.com/?n={n + 1}"})

    async def run():
        async with _client(handler) as c:
            await ur.safe_get(c, "https://example.com/?n=0")
    with pytest.raises(UnsafeURLError, match="redirects"):
        asyncio.run(run())


def test_public_redirect_followed_and_size_capped(monkeypatch):
    monkeypatch.setattr(ur, "MAX_BYTES", 1000)

    def handler(req):
        if req.url.path == "/old":
            return httpx.Response(302, headers={"location": "/new"})
        return httpx.Response(200, text="x" * 50_000)

    async def run():
        async with _client(handler) as c:
            return await ur.safe_get(c, "https://example.com/old")
    status, text, final = asyncio.run(run())
    assert status == 200 and final == "https://example.com/new" and len(text) == 1000


def test_research_url_route_rejects_private_targets(flask_app):
    client = flask_app.app.test_client()
    r = client.post("/research_url", json={"url": "http://169.254.169.254/latest/meta-data/"})
    assert r.status_code == 400 and "not allowed" in r.get_json()["error"]
    r = client.post("/research_url", json={"url": "file:///etc/passwd"})
    assert r.status_code == 400
