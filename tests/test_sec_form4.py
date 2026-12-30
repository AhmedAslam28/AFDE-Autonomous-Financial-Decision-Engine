"""Form 4 XML parsing, buy/sell/grant separation, distinct-insider cluster logic."""
import asyncio
import json
from datetime import date

import httpx
import pytest

from conftest import fixture_text
from mcp_servers import sec_server as sec

AS_OF = date(2024, 3, 15)


def _tx(*names):
    out = []
    for n in names:
        out.extend(sec.parse_form4_xml(fixture_text(n))["transactions"])
    return out


def test_parse_open_market_purchase_reads_code_shares_price_value_and_owner():
    doc = sec.parse_form4_xml(fixture_text("form4_buy_ceo.xml"))
    assert doc["issuer"]["ticker"] == "EXMP"
    assert doc["owners"][0] == {"cik": "0001000001", "name": "Smith Jane",
                                "role": "Chief Executive Officer"}
    t1, t2 = doc["transactions"]
    assert (t1["code"], t1["shares"], t1["price"], t1["value"]) == ("P", 1000.0, 50.0, 50000.0)
    assert t2["value"] == 25500.0
    assert t1["owner_name"] == "Smith Jane" and t1["code_meaning"] == "open-market purchase"


def test_parse_grant_exercise_withholding_and_missing_price():
    doc = sec.parse_form4_xml(fixture_text("form4_grant.xml"))
    codes = [t["code"] for t in doc["transactions"]]
    assert codes == ["A", "M", "F"]                     # derivative table is ignored
    grant = doc["transactions"][0]
    assert grant["price"] is None and grant["value"] is None   # footnoted price
    assert doc["owners"][0]["role"] == "Director, COO"


def test_parse_rejects_non_form4():
    with pytest.raises(ValueError):
        sec.parse_form4_xml("<html><body>not xml")
    with pytest.raises(ValueError):
        sec.parse_form4_xml("<?xml version='1.0'?><somethingElse/>")


def test_grants_and_sales_are_not_buying():
    s = sec.summarize_insider_activity(_tx("form4_grant.xml", "form4_sell.xml"), AS_OF, 90)
    assert s["buy_count"] == 0 and s["distinct_buyers"] == 0
    assert s["sell_count"] == 1 and s["sell_value"] == 550000.0
    assert s["other_codes"] == {"A": 1, "M": 1, "F": 1}
    assert s["net_value"] == -550000.0
    assert s["cluster_buy"] is False


def test_same_insider_buying_twice_is_one_insider():
    s = sec.summarize_insider_activity(
        _tx("form4_buy_ceo.xml", "form4_buy_ceo_again.xml", "form4_buy_director.xml"), AS_OF, 90)
    assert s["buy_count"] == 4
    assert s["distinct_buyers"] == 2
    assert s["cluster_buyers"] == 2
    assert s["cluster_buy"] is False


def test_three_distinct_open_market_buyers_is_a_cluster():
    s = sec.summarize_insider_activity(
        _tx("form4_buy_ceo.xml", "form4_buy_director.xml", "form4_buy_cfo.xml",
            "form4_sell.xml", "form4_grant.xml"), AS_OF, 90)
    assert s["distinct_buyers"] == 3 and s["cluster_buy"] is True
    assert s["buy_value"] == pytest.approx(50000 + 25500 + 98000 + 15900)
    assert s["sell_value"] == 550000.0           # reported separately, not netted away
    assert s["net_value"] == pytest.approx(s["buy_value"] - 550000.0)


def test_cluster_window_and_lookback_window():
    txs = _tx("form4_buy_ceo.xml", "form4_buy_director.xml", "form4_buy_cfo.xml")
    # 10-day window from 2024-03-15 only contains the CFO (03-12) and director (03-05)
    s = sec.summarize_insider_activity(txs, AS_OF, days_back=10)
    assert s["distinct_buyers"] == 2 and s["cluster_buy"] is False
    # Much later: everything falls outside the 90-day window
    s = sec.summarize_insider_activity(txs, date(2024, 12, 31), days_back=90)
    assert s["transactions_in_window"] == 0


# ── fetch path with a mocked EDGAR (no network) ───────────────────────

def _mock_edgar(requests_seen):
    tickers = {"0": {"cik_str": 320193, "ticker": "EXMP", "title": "Example Corp"}}
    submissions = {"filings": {"recent": {
        "form":            ["4", "4", "10-Q", "4", "4"],
        "filingDate":      ["2024-03-12", "2024-03-05", "2024-03-01", "2024-03-02", "2023-01-01"],
        "accessionNumber": ["0001-24-000003", "0001-24-000002", "0001-24-000009",
                            "0001-24-000005", "0001-23-000001"],
        "primaryDocument": ["xslF345X05/cfo.xml", "xslF345X05/dir.xml", "q.htm",
                            "xslF345X05/broken.xml", "xslF345X05/old.xml"],
    }}}
    docs = {"cfo.xml": fixture_text("form4_buy_cfo.xml"),
            "dir.xml": fixture_text("form4_buy_director.xml"),
            "broken.xml": "<not-xml"}

    def handler(request: httpx.Request):
        requests_seen.append(request)
        url = str(request.url)
        if url.endswith("company_tickers.json"):
            return httpx.Response(200, json=tickers)
        if "submissions/CIK0000320193.json" in url:
            return httpx.Response(200, json=submissions)
        name = url.rsplit("/", 1)[-1]
        if "/Archives/edgar/data/320193/" in url and name in docs:
            return httpx.Response(200, text=docs[name])
        return httpx.Response(404)
    return handler


def test_fetch_insider_summary_parses_xml_and_caches_cik(tmp_path, monkeypatch):
    monkeypatch.setattr(sec, "CIK_CACHE_FILE", str(tmp_path / "cache" / "company_tickers.json"))
    monkeypatch.setattr(sec, "_cik_map", {})
    monkeypatch.setattr(sec, "_cik_loaded_at", 0.0)
    monkeypatch.setattr(sec, "SEC_MAX_RPS", 1000.0)
    monkeypatch.setattr(sec, "_limiter", None)
    seen = []

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(_mock_edgar(seen))) as c:
            a = await sec.fetch_insider_summary("EXMP", 90, client=c, as_of=AS_OF)
            b = await sec.fetch_insider_summary("exmp", 90, client=c, as_of=AS_OF)
            return a, b

    first, second = asyncio.run(run())
    assert first["cik"] == "0000320193"
    assert first["form4_filings"] == 3 and first["form4_parsed"] == 2 and first["form4_failed"] == 1
    assert first["distinct_buyers"] == 2 and first["buy_value"] == pytest.approx(98000 + 15900)
    assert "CIK=0000320193" in first["source_url"]
    # Raw XML URL: xsl directory stripped, accession without dashes
    assert any(str(r.url).endswith("/320193/000124000003/cfo.xml") for r in seen)
    # User-Agent from env on every request
    assert all(r.headers["User-Agent"] == sec.SEC_USER_AGENT for r in seen)
    # company_tickers.json fetched once (in-memory + disk cache), not per call
    assert sum(str(r.url).endswith("company_tickers.json") for r in seen) == 1
    assert json.loads((tmp_path / "cache" / "company_tickers.json").read_text())["EXMP"] == "0000320193"
    assert second["cik"] == first["cik"]


def test_rate_limiter_spaces_requests():
    import time
    lim = sec._RateLimiter(rps=50)   # 20 ms spacing

    async def run():
        t0 = time.monotonic()
        for _ in range(5):
            await lim.wait()
        return time.monotonic() - t0

    assert asyncio.run(run()) >= 0.075
