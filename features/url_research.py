"""
features/url_research.py

Research mode — fetch any URL and extract usable text for the sentiment agent.

Supports:
  - News articles (Reuters, WSJ, CNBC, Bloomberg, etc.)
  - Reddit posts and comments
  - Company blog posts / press releases
  - Earnings call transcripts
  - Any public webpage

Returns a ResearchContext that gets injected into the sentiment agent
as supplementary evidence alongside (or instead of) Tavily search.
"""

from __future__ import annotations
import asyncio
import ipaddress
import logging
import re
import socket
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse

logger = logging.getLogger(__name__)

# ── SSRF guard ────────────────────────────────────────────────────────
# User-supplied URLs are fetched server-side, so every hop is checked:
# http/https only, the hostname must resolve ONLY to public addresses
# (no private, loopback, link-local/metadata, reserved, multicast, CGNAT),
# redirects are followed manually (max 3) and re-checked, with a timeout and
# a response-size cap.
# Residual risk: DNS rebinding between our resolve and httpx's connect. Run
# the app with egress firewalling to metadata/private ranges as well.

MAX_REDIRECTS  = 3
FETCH_TIMEOUT  = 10.0
MAX_BYTES      = 2_000_000
ALLOWED_PORTS  = {None, 80, 443}


class UnsafeURLError(ValueError):
    pass


def _ip_is_public(ip: ipaddress._BaseAddress) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


def resolve_host(host: str) -> list[str]:
    """DNS lookup (separate function so tests can stub it)."""
    return list({ai[4][0] for ai in socket.getaddrinfo(host, None)})


def validate_public_url(url: str) -> str:
    """Raise UnsafeURLError unless url is http(s) on a public host. Returns url."""
    try:
        p = urlparse(url)
    except ValueError as e:
        raise UnsafeURLError(f"Malformed URL: {e}")
    if p.scheme not in ("http", "https"):
        raise UnsafeURLError("Only http and https URLs are allowed")
    if not p.hostname:
        raise UnsafeURLError("URL has no host")
    if p.username or p.password:
        raise UnsafeURLError("Credentials in URLs are not allowed")
    try:
        port = p.port
    except ValueError:
        raise UnsafeURLError("Invalid port")
    if port not in ALLOWED_PORTS:
        raise UnsafeURLError("Only ports 80 and 443 are allowed")
    host = p.hostname.strip("[]")
    try:
        addrs = [host] if _is_ip_literal(host) else resolve_host(host)
    except OSError:
        raise UnsafeURLError(f"Could not resolve {host}")
    if not addrs:
        raise UnsafeURLError(f"Could not resolve {host}")
    for a in addrs:
        if not _ip_is_public(ipaddress.ip_address(a.split("%")[0])):
            raise UnsafeURLError(f"{host} resolves to a non-public address")
    return url


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


async def safe_get(client, url: str, headers: dict | None = None) -> tuple[int, str, str]:
    """
    GET with the SSRF guard applied to the URL and to every redirect hop.
    Returns (status_code, text, final_url). Raises UnsafeURLError.
    """
    for _ in range(MAX_REDIRECTS + 1):
        await asyncio.get_running_loop().run_in_executor(None, validate_public_url, url)
        async with client.stream("GET", url, headers=headers, follow_redirects=False,
                                 timeout=FETCH_TIMEOUT) as resp:
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = resp.headers.get("location")
                if not loc:
                    return resp.status_code, "", url
                url = urljoin(url, loc)
                continue
            body = bytearray()
            async for chunk in resp.aiter_bytes():
                body.extend(chunk)
                if len(body) > MAX_BYTES:
                    logger.info("url_research: truncated %s at %d bytes", url, MAX_BYTES)
                    break
            enc = resp.encoding or "utf-8"
            return resp.status_code, bytes(body[:MAX_BYTES]).decode(enc, errors="replace"), url
    raise UnsafeURLError(f"Too many redirects (max {MAX_REDIRECTS})")


@dataclass
class ResearchContext:
    url:         str
    title:       str
    text:        str        # extracted clean text, capped at 6000 chars
    domain:      str
    word_count:  int
    is_reddit:   bool = False
    is_news:     bool = False


async def fetch_url_content(url: str) -> ResearchContext | None:
    """
    Fetch a URL and extract clean text content.
    Handles news articles, Reddit posts, and general webpages.
    Raises UnsafeURLError for URLs that fail the SSRF guard.
    """
    validate_public_url(url)
    try:
        import httpx
        from html.parser import HTMLParser

        parsed = urlparse(url)
        domain = parsed.netloc.lower().replace("www.", "")
        is_reddit = "reddit.com" in domain
        is_news   = any(d in domain for d in [
            "reuters.com", "bloomberg.com", "wsj.com", "cnbc.com",
            "marketwatch.com", "ft.com", "businessinsider.com",
            "seekingalpha.com", "fool.com", "barrons.com"
        ])

        headers_extended = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.5",
        }

        async with httpx.AsyncClient(timeout=FETCH_TIMEOUT) as client:
            status, html, _ = await safe_get(client, url, headers_extended)
            # Accept 200 and also 403 where we still get partial HTML
            if status not in (200, 403):
                return None
            # If we got blocked (403 or very short response), try archive.org
            if status == 403 or len(html) < 500:
                try:
                    from urllib.parse import quote
                    archive_url = ("https://archive.org/wayback/available?url="
                                   + quote(url.replace('https://','').replace('http://',''), safe=""))
                    st, body, _ = await safe_get(client, archive_url)
                    if st == 200:
                        import json
                        archived = json.loads(body).get("archived_snapshots",{}).get("closest",{}).get("url")
                        if archived:
                            st2, html2, _ = await safe_get(client, archived, headers_extended)
                            if st2 == 200 and len(html2) > 500:
                                html = html2
                except UnsafeURLError:
                    raise
                except Exception as e:
                    logger.info("archive.org fallback failed for %s: %s", url, e)
            if len(html) < 200:
                return None

        # Extract clean text using simple HTML parser
        class TextExtractor(HTMLParser):
            def __init__(self):
                super().__init__()
                self.texts = []
                self.skip  = False
                self.title = ""
                self._in_title = False

            def handle_starttag(self, tag, attrs):
                if tag in ("script", "style", "nav", "footer", "header", "aside"):
                    self.skip = True
                if tag == "title":
                    self._in_title = True

            def handle_endtag(self, tag):
                if tag in ("script", "style", "nav", "footer", "header", "aside"):
                    self.skip = False
                if tag == "title":
                    self._in_title = False

            def handle_data(self, data):
                if self._in_title:
                    self.title = data.strip()
                if not self.skip:
                    text = data.strip()
                    if len(text) > 20:
                        self.texts.append(text)

        extractor = TextExtractor()
        extractor.feed(html)

        full_text = " ".join(extractor.texts)

        # Clean up whitespace
        full_text = re.sub(r'\s+', ' ', full_text).strip()
        full_text = re.sub(r'(\. ){2,}', '. ', full_text)

        # For Reddit, try to extract post body more specifically
        if is_reddit:
            # Reddit puts post content in specific patterns
            post_match = re.search(r'"body":"([^"]{100,})"', html)
            if post_match:
                import json
                try:
                    body = json.loads(f'"{post_match.group(1)}"')
                    full_text = body + "\n\n" + full_text[:2000]
                except Exception:
                    pass

        word_count = len(full_text.split())
        # Cap at 6000 chars for LLM context
        capped_text = full_text[:6000]

        return ResearchContext(
            url=url, title=extractor.title or domain,
            text=capped_text, domain=domain,
            word_count=word_count,
            is_reddit=is_reddit, is_news=is_news,
        )

    except UnsafeURLError:
        raise
    except Exception as e:
        logger.info("fetch_url_content failed for %s: %s", url, e)
        return None


def research_to_sentiment_context(ctx: ResearchContext, ticker: str) -> str:
    """
    Format a ResearchContext into a string for injection into the sentiment agent.
    """
    source_type = "Reddit post" if ctx.is_reddit else "news article" if ctx.is_news else "web page"
    return f"""
=== RESEARCH CONTEXT (user-provided {source_type}) ===
Source: {ctx.url}
Domain: {ctx.domain}
Title:  {ctx.title}
Words:  {ctx.word_count}

Content:
{ctx.text}

INSTRUCTION: This user-provided source is supplementary evidence for {ticker.upper()} sentiment.
Weight it alongside (not instead of) live news data.
Note the source type ({source_type}) when citing this in your analysis.
=== END RESEARCH CONTEXT ===
"""


async def extract_ticker_from_url(url: str) -> str | None:
    """Try to detect a stock ticker mentioned in a URL or its content."""
    # Check URL itself first
    url_upper = url.upper()
    common_tickers = [
        "AAPL","MSFT","GOOGL","AMZN","NVDA","META","TSLA","JPM",
        "JNJ","BRK","NFLX","AMD","INTC","CRM","ORCL","PYPL","UBER",
        "LYFT","SNAP","SQ","SHOP","SPOT","ZM","COIN","PLTR","RBLX"
    ]
    for t in common_tickers:
        if t in url_upper:
            return t

    # Try fetching and scanning content
    try:
        ctx = await fetch_url_content(url)
    except UnsafeURLError:
        return None
    if not ctx:
        return None

    text_upper = ctx.text.upper()
    for t in common_tickers:
        if f"({t})" in text_upper or f"NASDAQ: {t}" in text_upper or f"NYSE: {t}" in text_upper:
            return t

    return None