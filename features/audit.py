"""
features/audit.py

Explainability audit trail — every computed data point links back to its source.

Sources are attached at the DATA level: each Metric produced by scoring/
carries the source it was fetched from and a URL (Yahoo Finance page for
yfinance figures, the company's EDGAR Form 4 list using its real CIK, the FRED
series, the news article). Nothing is guessed from keywords.

LLM agent data points are listed separately and labelled as narrative: they are
explanations, not inputs to the verdict.

Returns an audit_trail dict that gets embedded in the final result JSON.
UI renders each data point as a clickable link.
"""

from __future__ import annotations


# ── URL builders ──────────────────────────────────────────────────────

def _edgar(cik: str | None, form: str, count: int) -> str | None:
    if not cik:
        return None
    return (f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany"
            f"&CIK={cik}&type={form}&dateb=&owner=include&count={count}")

def sec_10k_url(cik: str | None) -> str | None:
    return _edgar(cik, "10-K", 5)

def sec_form4_url(cik: str | None) -> str | None:
    return _edgar(cik, "4", 40)

def fred_series_url(series: str = "T10Y2Y") -> str:
    return f"https://fred.stlouisfed.org/series/{series}"

def yahoo_ticker_url(ticker: str) -> str:
    return f"https://finance.yahoo.com/quote/{ticker}/"

def yahoo_stats_url(ticker: str) -> str:
    return f"https://finance.yahoo.com/quote/{ticker}/key-statistics/"


def _metric_points(factor) -> list[dict]:
    return [{
        "text":   f"{m.label}: {m.display}",
        "source": m.source,
        "url":    m.url,
        "sub_score": round(m.score, 1) if m.score is not None else None,
        "computed": True,
    } for m in factor.metrics]


def build_audit_trail(
    ticker: str,
    signals: dict,          # agent_name → AgentSignal
    decision: str,
    timestamp: str,
    doc_filename: str | None = None,
    scorecard=None,         # scoring.Scorecard
) -> dict:
    """
    Build a full audit trail for a completed analysis.
    Returns dict with per-agent source links and data point annotations.
    """
    cik = getattr(scorecard, "cik", None)
    trail = {
        "ticker":     ticker,
        "decision":   decision,
        "timestamp":  timestamp,
        "cik":        cik,
        "agents":     {},
        "sources_used": [],
    }
    sources_seen = set()
    factors = getattr(scorecard, "factors", {}) or {}

    for agent_name, sig in signals.items():
        if hasattr(sig, 'data_points'):
            data_points = sig.data_points
            source      = getattr(sig, 'source', 'live')
            summary     = sig.summary
        else:
            data_points = sig.get('data_points', [])
            source      = sig.get('source', 'live')
            summary     = sig.get('summary', '')

        factor = factors.get(agent_name)
        points = _metric_points(factor) if factor else []
        for p in points:
            sources_seen.add(p["source"])

        narrative = [{
            "text":   dp,
            "source": f"Uploaded: {doc_filename}" if source == "document" and doc_filename
                      else "Agent narrative (LLM — not used in scoring)",
            "url":    None,
            "computed": False,
        } for dp in data_points]

        agent_source_url = (factor.source_url if factor and factor.source_url else {
            "fundamental": yahoo_stats_url(ticker),
            "insider":     sec_form4_url(cik),
            "macro":       fred_series_url(),
            "sentiment":   f"https://finance.yahoo.com/quote/{ticker}/news/",
        }.get(agent_name, yahoo_ticker_url(ticker)))

        trail["agents"][agent_name] = {
            "source_label": source,
            "source_url":   agent_source_url,
            "factor_score": round(factor.score, 1) if factor and factor.score is not None else None,
            "coverage":     round(factor.coverage, 3) if factor else None,
            "missing":      list(factor.missing) if factor else [],
            "data_points":  points + narrative,
            "summary":      summary,
        }

    trail["sources_used"] = sorted(sources_seen)

    # Standard reference links (EDGAR links use the real CIK, not the ticker)
    links = {
        "Yahoo Finance":      yahoo_stats_url(ticker),
        "FRED macro data":    fred_series_url(),
    }
    if cik:
        links["SEC EDGAR filings"]  = sec_10k_url(cik)
        links["SEC Form 4 insider"] = sec_form4_url(cik)
    trail["reference_links"] = links
    return trail
