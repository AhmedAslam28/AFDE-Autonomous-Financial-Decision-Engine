"""
mcp_servers/sec_server.py

Real MCP server — SEC EDGAR tools.
Tools: get_sec_filings, get_insider_transactions

Insider data is read from the Form 4 XML itself, not just the filing index:
each recent Form 4 is downloaded and its nonDerivativeTransaction rows are
parsed for the transaction code (P = open-market purchase, S = open-market
sale, A = grant, M = option exercise, F = tax withholding, G = gift, ...),
shares, price, $ value and the reporting owner's name and role.

"Cluster buying" = 3+ DISTINCT insiders with code P inside the cluster window.

The parsing/summary functions are pure (parse_form4_xml, summarize_insider_activity)
so they can be unit tested against fixture XML. The fetch functions are also
imported directly by scoring/data_layer.py (same code path as the MCP tool).

SEC fair-access rules: max 10 requests/second and a descriptive User-Agent with
contact details (env SEC_USER_AGENT). Each process is throttled to SEC_MAX_RPS
(default 3) because several processes (MCP subprocesses + the web app's data
layer) may hit EDGAR at the same time.
"""

import asyncio
import json
import logging
import os
import sys
import time
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mcp.server import Server
from mcp.server.stdio import stdio_server
import mcp.types as types
import httpx
from defusedxml import ElementTree as ET

from config import DATA_DIR

logger = logging.getLogger(__name__)

server = Server("sec-server")

_DEFAULT_UA = "AFDE-Research admin@example.com"
SEC_USER_AGENT = os.getenv("SEC_USER_AGENT", "") or _DEFAULT_UA
HEADERS = {"User-Agent": SEC_USER_AGENT, "Accept-Encoding": "gzip, deflate"}
if SEC_USER_AGENT == _DEFAULT_UA:
    logger.warning("SEC_USER_AGENT not set — SEC asks for 'Company Name contact@email'.")

SEC_MAX_RPS          = float(os.getenv("SEC_MAX_RPS", "3"))
CIK_CACHE_TTL        = float(os.getenv("CIK_CACHE_TTL_HOURS", "24")) * 3600
CIK_CACHE_FILE       = os.path.join(DATA_DIR, "cache", "company_tickers.json")
FORM4_MAX_FILINGS    = int(os.getenv("FORM4_MAX_FILINGS", "25"))
CLUSTER_MIN_INSIDERS = 3
CLUSTER_WINDOW_DAYS  = 30

TRANSACTION_CODES = {
    "P": "open-market purchase",
    "S": "open-market sale",
    "A": "grant/award",
    "M": "option exercise",
    "F": "tax withholding",
    "G": "gift",
    "D": "disposition to issuer",
    "C": "conversion",
    "X": "option exercise (in-the-money)",
}


# ── Rate limiting ─────────────────────────────────────────────────────

class _RateLimiter:
    """Minimum spacing between requests, shared by every coroutine in this process."""
    def __init__(self, rps: float):
        self.interval = 1.0 / max(rps, 0.1)
        self._lock = asyncio.Lock()
        self._next = 0.0

    async def wait(self) -> None:
        async with self._lock:
            now = time.monotonic()
            if now < self._next:
                await asyncio.sleep(self._next - now)
            self._next = max(now, self._next) + self.interval


_limiter: _RateLimiter | None = None
_limiter_loop = None


async def _sec_get(client: httpx.AsyncClient, url: str) -> httpx.Response:
    global _limiter, _limiter_loop
    loop = asyncio.get_running_loop()
    if _limiter is None or _limiter_loop is not loop:   # asyncio.Lock is loop-bound
        _limiter, _limiter_loop = _RateLimiter(SEC_MAX_RPS), loop
    await _limiter.wait()
    return await client.get(url, headers=HEADERS)


# ── Ticker → CIK (cached) ─────────────────────────────────────────────

_cik_map: dict[str, str] = {}
_cik_loaded_at = 0.0


def _load_cik_cache_file() -> dict[str, str] | None:
    try:
        if time.time() - os.path.getmtime(CIK_CACHE_FILE) > CIK_CACHE_TTL:
            return None
        with open(CIK_CACHE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _build_cik_map(raw: dict) -> dict[str, str]:
    return {v["ticker"].upper(): str(v["cik_str"]).zfill(10)
            for v in raw.values() if v.get("ticker") and v.get("cik_str") is not None}


async def _resolve_cik(ticker: str, client: httpx.AsyncClient) -> str | None:
    """Ticker → 10-digit CIK. company_tickers.json is cached in memory and on
    disk for CIK_CACHE_TTL_HOURS instead of being downloaded on every call."""
    global _cik_map, _cik_loaded_at
    if not _cik_map or time.time() - _cik_loaded_at > CIK_CACHE_TTL:
        cached = _load_cik_cache_file()
        if cached:
            _cik_map, _cik_loaded_at = cached, time.time()
        else:
            resp = await _sec_get(client, "https://www.sec.gov/files/company_tickers.json")
            if resp.status_code != 200:
                logger.warning("company_tickers.json fetch failed: HTTP %s", resp.status_code)
                return _cik_map.get(ticker.upper())
            _cik_map, _cik_loaded_at = _build_cik_map(resp.json()), time.time()
            try:
                os.makedirs(os.path.dirname(CIK_CACHE_FILE), exist_ok=True)
                with open(CIK_CACHE_FILE, "w", encoding="utf-8") as f:
                    json.dump(_cik_map, f)
            except OSError as e:
                logger.warning("Could not write CIK cache: %s", e)
    return _cik_map.get(ticker.upper().replace(".", "-"))


def form4_list_url(cik: str) -> str:
    return (f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany"
            f"&CIK={cik}&type=4&dateb=&owner=include&count=40")


def filings_list_url(cik: str, form_type: str) -> str:
    return (f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany"
            f"&CIK={cik}&type={form_type}&dateb=&owner=include&count=10")


# ── Form 4 parsing (pure) ─────────────────────────────────────────────

def _txt(node, path: str) -> str | None:
    if node is None:
        return None
    el = node.find(path)
    if el is None or el.text is None:
        return None
    return el.text.strip() or None


def _num(node, path: str) -> float | None:
    v = _txt(node, path)
    try:
        return float(v.replace(",", "")) if v is not None else None
    except ValueError:
        return None


def _flag(node, path: str) -> bool:
    return (_txt(node, path) or "").lower() in ("1", "true")


def parse_form4_xml(xml_text: str | bytes) -> dict:
    """
    Parse one Form 4 ownership XML document.
    Returns {"issuer": {...}, "owners": [...], "transactions": [...]}.
    Raises ValueError if the document is not a parseable Form 4.
    """
    try:
        root = ET.fromstring(xml_text)
    except Exception as e:   # defusedxml raises its own subclasses too
        raise ValueError(f"Invalid Form 4 XML: {e}") from e
    if root.tag != "ownershipDocument":
        raise ValueError(f"Not an ownershipDocument (root={root.tag})")

    owners = []
    for ro in root.findall("reportingOwner"):
        rel = ro.find("reportingOwnerRelationship")
        roles = []
        if _flag(rel, "isDirector"):        roles.append("Director")
        if _flag(rel, "isOfficer"):         roles.append(_txt(rel, "officerTitle") or "Officer")
        if _flag(rel, "isTenPercentOwner"): roles.append("10% owner")
        if _flag(rel, "isOther"):           roles.append(_txt(rel, "otherText") or "Other")
        owners.append({
            "cik":  _txt(ro, "reportingOwnerId/rptOwnerCik"),
            "name": _txt(ro, "reportingOwnerId/rptOwnerName") or "Unknown",
            "role": ", ".join(roles) or "Unknown",
        })
    # Joint filings list several owners for the same shares; attribute the
    # transactions to the first owner so one trade is not counted twice.
    owner = owners[0] if owners else {"cik": None, "name": "Unknown", "role": "Unknown"}

    transactions = []
    for tx in root.findall("nonDerivativeTable/nonDerivativeTransaction"):
        code   = _txt(tx, "transactionCoding/transactionCode")
        shares = _num(tx, "transactionAmounts/transactionShares/value")
        price  = _num(tx, "transactionAmounts/transactionPricePerShare/value")
        transactions.append({
            "date":            _txt(tx, "transactionDate/value"),
            "code":            code,
            "code_meaning":    TRANSACTION_CODES.get(code or "", "other"),
            "security":        _txt(tx, "securityTitle/value"),
            "shares":          shares,
            "price":           price,
            "value":           round(shares * price, 2) if shares is not None and price is not None else None,
            "acquired_disposed": _txt(tx, "transactionAmounts/transactionAcquiredDisposedCode/value"),
            "owner_cik":       owner["cik"],
            "owner_name":      owner["name"],
            "owner_role":      owner["role"],
        })

    return {
        "issuer": {
            "cik":    _txt(root, "issuer/issuerCik"),
            "name":   _txt(root, "issuer/issuerName"),
            "ticker": _txt(root, "issuer/issuerTradingSymbol"),
        },
        "period":       _txt(root, "periodOfReport"),
        "owners":       owners,
        "transactions": transactions,
    }


def _to_date(s: str | None) -> date | None:
    if not s:
        return None
    try:
        return datetime.strptime(s[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def summarize_insider_activity(
    transactions: list[dict],
    as_of: date,
    days_back: int,
    cluster_window_days: int = CLUSTER_WINDOW_DAYS,
) -> dict:
    """
    Aggregate parsed non-derivative transactions inside [as_of - days_back, as_of].
    Buys (P) and sells (S) are reported separately; other codes are counted but
    never treated as buying. cluster_buy = 3+ distinct insiders with a P
    transaction in the last min(cluster_window_days, days_back) days.
    """
    start         = as_of - timedelta(days=days_back)
    cluster_start = as_of - timedelta(days=min(cluster_window_days, days_back))

    def _who(t):  # distinct insider identity
        return t.get("owner_cik") or (t.get("owner_name") or "").strip().lower()

    in_window = [t for t in transactions
                 if (d := _to_date(t.get("date"))) is not None and start <= d <= as_of]
    buys  = [t for t in in_window if t.get("code") == "P"]
    sells = [t for t in in_window if t.get("code") == "S"]
    other: dict[str, int] = {}
    for t in in_window:
        if t.get("code") not in ("P", "S"):
            other[t.get("code") or "?"] = other.get(t.get("code") or "?", 0) + 1

    cluster_buyers = {_who(t) for t in buys if _to_date(t["date"]) >= cluster_start}
    buy_value  = round(sum(t["value"] or 0 for t in buys), 2)
    sell_value = round(sum(t["value"] or 0 for t in sells), 2)

    return {
        "window_days":          days_back,
        "transactions_in_window": len(in_window),
        "buy_count":            len(buys),
        "sell_count":           len(sells),
        "distinct_buyers":      len({_who(t) for t in buys}),
        "distinct_sellers":     len({_who(t) for t in sells}),
        "buy_shares":           round(sum(t["shares"] or 0 for t in buys), 2),
        "sell_shares":          round(sum(t["shares"] or 0 for t in sells), 2),
        "buy_value":            buy_value,
        "sell_value":           sell_value,
        "net_value":            round(buy_value - sell_value, 2),
        "other_codes":          other,
        "cluster_window_days":  min(cluster_window_days, days_back),
        "cluster_buyers":       len(cluster_buyers),
        "cluster_buy":          len(cluster_buyers) >= CLUSTER_MIN_INSIDERS,
    }


# ── MCP tool plumbing ─────────────────────────────────────────────────

@server.list_tools()
async def list_tools() -> list[types.Tool]:
    return [
        types.Tool(
            name="get_sec_filings",
            description="Fetch recent SEC filing metadata for a ticker (10-K, 10-Q, 8-K, S-1).",
            inputSchema={
                "type": "object",
                "properties": {
                    "ticker":    {"type": "string"},
                    "form_type": {"type": "string", "default": "10-K"},
                    "limit":     {"type": "integer", "default": 3}
                },
                "required": ["ticker"]
            }
        ),
        types.Tool(
            name="get_insider_transactions",
            description=("Parse recent SEC Form 4 filings: open-market buys (P) vs sells (S) vs "
                         "grants/exercises, $ values, insider names/roles. Cluster buying = 3+ "
                         "distinct insiders making open-market purchases within 30 days."),
            inputSchema={
                "type": "object",
                "properties": {
                    "ticker":    {"type": "string"},
                    "days_back": {"type": "integer", "default": 90}
                },
                "required": ["ticker"]
            }
        ),
    ]


@server.call_tool()
async def call_tool(name: str, arguments: dict) -> list[types.TextContent]:
    if name == "get_sec_filings":
        result = await _get_sec_filings(
            arguments["ticker"],
            arguments.get("form_type", "10-K"),
            arguments.get("limit", 3)
        )
    elif name == "get_insider_transactions":
        result = await _get_insider_transactions(
            arguments["ticker"],
            arguments.get("days_back", 90)
        )
    else:
        raise ValueError(f"Unknown tool: {name}")
    return [types.TextContent(type="text", text=json.dumps(result, default=str))]


async def _get_sec_filings(ticker: str, form_type: str, limit: int) -> dict:
    async with httpx.AsyncClient(timeout=15) as client:
        cik = await _resolve_cik(ticker, client)
        if not cik:
            return {"error": f"CIK not found for {ticker}"}
        resp = await _sec_get(client, f"https://data.sec.gov/submissions/CIK{cik}.json")
        if resp.status_code != 200:
            return {"error": "SEC submissions fetch failed"}
        data   = resp.json()
        recent = data.get("filings", {}).get("recent", {})
        forms  = recent.get("form", [])
        dates  = recent.get("filingDate", [])
        accnos = recent.get("accessionNumber", [])
        matches = [
            {
                "form": forms[i],
                "date": dates[i],
                "accession": accnos[i],
                "url": (f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/"
                        f"{accnos[i].replace('-', '')}/"),
            }
            for i in range(min(len(forms), 100))
            if forms[i] == form_type
        ][:limit]
        return {
            "ticker":    ticker.upper(),
            "company":   data.get("name", ticker),
            "cik":       cik,
            "form_type": form_type,
            "filings":   matches,
            "source_url": filings_list_url(cik, form_type),
        }


async def fetch_insider_summary(
    ticker: str,
    days_back: int = 90,
    client: httpx.AsyncClient | None = None,
    as_of: date | None = None,
) -> dict:
    """
    Fetch and parse Form 4 filings filed within days_back for a ticker.
    Used by the MCP tool and directly by scoring/data_layer.py.
    """
    as_of  = as_of or date.today()
    cutoff = (as_of - timedelta(days=days_back)).isoformat()
    own_client = client is None
    client = client or httpx.AsyncClient(timeout=15)
    try:
        cik = await _resolve_cik(ticker, client)
        if not cik:
            return {"ticker": ticker.upper(), "error": f"CIK not found for {ticker}"}
        resp = await _sec_get(client, f"https://data.sec.gov/submissions/CIK{cik}.json")
        if resp.status_code != 200:
            return {"ticker": ticker.upper(), "cik": cik, "error": "SEC submissions fetch failed"}
        recent = resp.json().get("filings", {}).get("recent", {})
        forms, dates = recent.get("form", []), recent.get("filingDate", [])
        accnos, docs = recent.get("accessionNumber", []), recent.get("primaryDocument", [])

        filings = [
            {"date": dates[i], "accession": accnos[i], "doc": docs[i] if i < len(docs) else ""}
            for i in range(len(forms))
            if forms[i] == "4" and dates[i] >= cutoff
        ][:FORM4_MAX_FILINGS]

        transactions, parsed, failed = [], 0, 0
        for f in filings:
            # primaryDocument is "xslF345X05/form4.xml" (rendered HTML);
            # dropping the xsl directory gives the raw XML.
            doc = f["doc"].split("/")[-1]
            url = (f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/"
                   f"{f['accession'].replace('-', '')}/{doc}")
            try:
                r = await _sec_get(client, url)
                r.raise_for_status()
                doc_data = parse_form4_xml(r.content)
                for t in doc_data["transactions"]:
                    t["filing_url"] = url
                    t["filed"] = f["date"]
                transactions.extend(doc_data["transactions"])
                parsed += 1
            except Exception as e:
                failed += 1
                logger.warning("Form 4 parse failed for %s %s: %s", ticker, url, e)

        summary = summarize_insider_activity(transactions, as_of, days_back)
        return {
            "ticker":          ticker.upper(),
            "cik":             cik,
            "days_back":       days_back,
            "form4_filings":   len(filings),
            "form4_parsed":    parsed,
            "form4_failed":    failed,
            **summary,
            "signal": ("Cluster buying: %d distinct insiders bought on the open market"
                       % summary["cluster_buyers"]) if summary["cluster_buy"] else
                      "No cluster buying (fewer than 3 distinct open-market buyers)",
            "transactions": [t for t in transactions if t.get("code") in ("P", "S")][:15],
            "source_url":   form4_list_url(cik),
        }
    finally:
        if own_client:
            await client.aclose()


async def _get_insider_transactions(ticker: str, days_back: int) -> dict:
    return await fetch_insider_summary(ticker, days_back)


async def main():
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())
