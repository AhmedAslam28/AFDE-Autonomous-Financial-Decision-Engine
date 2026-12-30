"""
scoring/data_layer.py — fetch RAW metrics for the scoring layer.

Calls the same functions the MCP servers expose as tools, but in-process
(the same pattern document_processor.py already uses for document_server).
Agents still reach these sources over MCP for their narrative; the numbers
that drive the verdict come from here, so an LLM never sits between the data
and the decision.

Every fetch is isolated: a failure becomes {"error": ...} for that source and
shows up as missing coverage, never as an exception.
"""
from __future__ import annotations
import asyncio
import logging

logger = logging.getLogger(__name__)

# Retry parameters for the reflection loop: attempt 2+ widens the window.
INSIDER_DAYS = {1: 90, 2: 180}


async def _safe(name: str, coro) -> dict:
    try:
        out = await coro
        return out if isinstance(out, dict) else {"error": f"unexpected {type(out).__name__}"}
    except Exception as e:
        logger.warning("data layer: %s failed: %s", name, e)
        return {"error": f"{type(e).__name__}: {e}"}


async def fetch_fundamental(ticker: str, attempt: int = 1) -> dict:
    from mcp_servers.market_data_server import _get_stock_info
    return await _safe("stock_info", _get_stock_info(ticker))


async def fetch_insider(ticker: str, attempt: int = 1) -> dict:
    from mcp_servers.sec_server import fetch_insider_summary
    days = INSIDER_DAYS.get(attempt, INSIDER_DAYS[2])
    return await _safe("insider", fetch_insider_summary(ticker, days_back=days))


async def fetch_macro(ticker: str = "", attempt: int = 1) -> dict:
    from mcp_servers.macro_server_proc import _get_yield_curve, _get_fed_rate, _get_vix
    yc, fed, vix = await asyncio.gather(
        _safe("yield_curve", _get_yield_curve()),
        _safe("fed_rate", _get_fed_rate()),
        _safe("vix", _get_vix()),
    )
    return {"yield_curve": yc, "fed": fed, "vix": vix}


async def fetch_sentiment(ticker: str, attempt: int = 1, company: str = "") -> dict:
    from mcp_servers.news_server import _search_news
    return await _safe("news", _search_news(ticker, company))


FETCHERS = {
    "fundamental": fetch_fundamental,
    "insider":     fetch_insider,
    "macro":       fetch_macro,
    "sentiment":   fetch_sentiment,
}


async def collect_raw(ticker: str, factor_names: list[str], attempt: int = 1) -> dict:
    """
    Fetch raw payloads for the given factors concurrently.
    Stock info is always fetched (it carries the current price used for
    forward tracking and alerts), even when the fundamental factor is not scored.
    """
    names = list(dict.fromkeys(["fundamental", *factor_names]))
    results = await asyncio.gather(*[FETCHERS[n](ticker, attempt) for n in names if n in FETCHERS])
    return dict(zip([n for n in names if n in FETCHERS], results))


async def refetch(ticker: str, factor: str, raw: dict, attempt: int) -> dict:
    """Re-fetch one factor (wider window on later attempts) and merge into raw."""
    if factor == "sentiment":
        company = (raw.get("fundamental") or {}).get("company_name") or ""
        new = await fetch_sentiment(ticker, attempt, company=company if company != ticker else "")
    else:
        new = await FETCHERS[factor](ticker, attempt)
    return {**raw, factor: new}
