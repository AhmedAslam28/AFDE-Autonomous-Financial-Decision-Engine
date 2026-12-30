"""
scoring/factors.py — per-factor scores from RAW data-layer payloads.

Every function here is pure: raw dict in, FactorScore out. Sub-scores are
piecewise-linear maps from a raw metric to 0-100 (50 = neutral); the factor
score is the mean of the sub-scores that had data, and coverage is the share of
expected inputs that had data. The breakpoints are deliberately simple and
documented so they can be argued with — they are a transparent heuristic, not
a fitted model.
"""
from __future__ import annotations
import math

from scoring.model import FactorScore, Metric

YF_SRC   = "Yahoo Finance (yfinance)"
FRED_SRC = "FRED (St. Louis Fed)"


def interp(x: float, points: list[tuple[float, float]]) -> float:
    """Piecewise-linear interpolation, clamped at both ends."""
    if x <= points[0][0]:
        return points[0][1]
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        if x <= x1:
            return y0 + (y1 - y0) * (x - x0) / (x1 - x0)
    return points[-1][1]


def _num(v) -> float | None:
    try:
        f = float(v)
        return None if math.isnan(f) or math.isinf(f) else f
    except (TypeError, ValueError):
        return None


def _mean(xs: list[float]) -> float | None:
    return sum(xs) / len(xs) if xs else None


# ── Fundamental (yfinance) ────────────────────────────────────────────

PE_CURVE      = [(8, 80), (15, 70), (25, 50), (40, 30), (60, 15)]
GROWTH_CURVE  = [(-0.20, 15), (-0.05, 35), (0.0, 42), (0.10, 62), (0.25, 80), (0.40, 88)]
OPMARGIN_CURVE = [(-0.10, 15), (0.0, 30), (0.10, 52), (0.20, 68), (0.35, 82)]
DE_CURVE      = [(0, 75), (50, 70), (100, 55), (200, 35), (400, 15)]   # yfinance D/E is in %
FCF_YIELD_CURVE = [(-0.05, 15), (0.0, 35), (0.02, 50), (0.05, 70), (0.08, 82)]


def score_fundamental(info: dict | None, ticker: str = "") -> FactorScore:
    expected = ["valuation (P/E)", "revenue growth", "operating margin",
                "debt/equity", "free-cash-flow yield"]
    url = (info or {}).get("source_url") or f"https://finance.yahoo.com/quote/{ticker}/key-statistics/"
    if not info or info.get("error"):
        return FactorScore("fundamental", None, 0.0, [], expected,
                           note=(info or {}).get("error", "no data"), source_url=url)

    metrics: list[Metric] = []
    missing: list[str] = []

    fpe, tpe = _num(info.get("forward_pe")), _num(info.get("pe_ratio"))
    pe, pe_label = (fpe, "Forward P/E") if fpe is not None else (tpe, "Trailing P/E")
    if pe is None:
        missing.append("valuation (P/E)")
    else:
        s = 20.0 if pe <= 0 else interp(pe, PE_CURVE)   # negative P/E = losses
        metrics.append(Metric("pe", pe_label, pe, f"{pe:.1f}x", s, YF_SRC, url))

    g = _num(info.get("revenue_growth"))
    if g is None:
        missing.append("revenue growth")
    else:
        metrics.append(Metric("revenue_growth", "Revenue growth (yoy)", g, f"{g:+.1%}",
                              interp(g, GROWTH_CURVE), YF_SRC, url))

    om = _num(info.get("operating_margins"))
    if om is None:
        missing.append("operating margin")
    else:
        metrics.append(Metric("operating_margin", "Operating margin", om, f"{om:.1%}",
                              interp(om, OPMARGIN_CURVE), YF_SRC, url))

    de = _num(info.get("debt_to_equity"))
    if de is None:
        missing.append("debt/equity")
    else:
        s = 25.0 if de < 0 else interp(de, DE_CURVE)     # negative equity
        metrics.append(Metric("debt_to_equity", "Debt/equity", de, f"{de / 100:.2f}x", s, YF_SRC, url))

    fcf, mcap = _num(info.get("free_cashflow")), _num(info.get("market_cap"))
    if fcf is None or not mcap:
        missing.append("free-cash-flow yield")
    else:
        y = fcf / mcap
        metrics.append(Metric("fcf_yield", "Free-cash-flow yield", y, f"{y:.2%}",
                              interp(y, FCF_YIELD_CURVE), YF_SRC, url))

    score = _mean([m.score for m in metrics if m.score is not None])
    return FactorScore("fundamental", score, len(metrics) / len(expected), metrics, missing,
                       source_url=url)


# ── Insider (parsed SEC Form 4) ───────────────────────────────────────

CLUSTER_SCORE = 85.0


def score_insider(summary: dict | None) -> FactorScore:
    expected = ["Form 4 filings"]
    if not summary or summary.get("error"):
        return FactorScore("insider", None, 0.0, [], expected,
                           note=(summary or {}).get("error", "no data"),
                           source_url=(summary or {}).get("source_url"))

    url  = summary.get("source_url")
    src  = "SEC EDGAR Form 4"
    filings, parsed = summary.get("form4_filings", 0), summary.get("form4_parsed", 0)
    # No Form 4s in the window is real data ("insiders did nothing"), not a gap.
    coverage = 1.0 if filings == 0 else parsed / filings
    missing  = [] if coverage >= 1.0 else [f"{filings - parsed} of {filings} Form 4 filings unparsed"]

    buy_v, sell_v = summary.get("buy_value", 0) or 0, summary.get("sell_value", 0) or 0
    if coverage == 0:
        score = None
    elif summary.get("cluster_buy"):
        score = CLUSTER_SCORE
    elif buy_v + sell_v == 0:
        score = 50.0   # only grants/exercises/withholding, or no activity
    else:
        r = (buy_v - sell_v) / (buy_v + sell_v)
        # Insider selling is common for liquidity/tax reasons, so it moves the
        # score half as much as buying does.
        score = 50 + 30 * r if r > 0 else 50 + 15 * r

    days = summary.get("window_days", summary.get("days_back"))
    metrics = [
        Metric("buys", f"Open-market buys (P), {days}d",
               summary.get("buy_count", 0),
               f"{summary.get('buy_count', 0)} tx by {summary.get('distinct_buyers', 0)} insiders, ${buy_v:,.0f}",
               None, src, url),
        Metric("sells", f"Open-market sales (S), {days}d",
               summary.get("sell_count", 0),
               f"{summary.get('sell_count', 0)} tx by {summary.get('distinct_sellers', 0)} insiders, ${sell_v:,.0f}",
               None, src, url),
        Metric("net_value", "Net insider $ (buys - sales)", summary.get("net_value", 0),
               f"${summary.get('net_value', 0):,.0f}", score, src, url),
        Metric("cluster_buy", f"Cluster buying ({summary.get('cluster_window_days', 30)}d, 3+ distinct P buyers)",
               bool(summary.get("cluster_buy")),
               f"{'yes' if summary.get('cluster_buy') else 'no'} ({summary.get('cluster_buyers', 0)} buyers)",
               None, src, url),
    ]
    if summary.get("other_codes"):
        other = ", ".join(f"{k}x{v}" for k, v in sorted(summary["other_codes"].items()))
        metrics.append(Metric("other_codes", "Grants/exercises/other (not buying)", other, other,
                              None, src, url))
    return FactorScore("insider", score, coverage, metrics, missing, source_url=url)


# ── Macro (FRED + VIX) ────────────────────────────────────────────────

SPREAD_CURVE = [(-1.0, 20), (-0.1, 38), (0.3, 52), (1.0, 65), (2.0, 70)]
FED_SCORES   = {"cutting": 65.0, "pausing": 50.0, "hiking": 35.0}
VIX_CURVE    = [(12, 62), (16, 60), (20, 50), (25, 38), (30, 25), (40, 12)]


def score_macro(raw: dict | None) -> FactorScore:
    expected = ["yield curve (2s10s)", "Fed funds trajectory", "VIX"]
    raw = raw or {}
    metrics: list[Metric] = []
    missing: list[str] = []

    yc = raw.get("yield_curve") or {}
    spread = _num(yc.get("spread_2s10s")) if not yc.get("error") else None
    if spread is None:
        missing.append("yield curve (2s10s)")
    else:
        metrics.append(Metric("spread_2s10s", "2s10s spread", spread,
                              f"{spread:+.2f} pp ({yc.get('curve_shape', '?')})",
                              interp(spread, SPREAD_CURVE), FRED_SRC,
                              yc.get("source_url") or "https://fred.stlouisfed.org/series/T10Y2Y"))

    fed = raw.get("fed") or {}
    traj = fed.get("trajectory") if not fed.get("error") else None
    if traj not in FED_SCORES:
        missing.append("Fed funds trajectory")
    else:
        metrics.append(Metric("fed_trajectory", "Fed funds", traj,
                              f"{fed.get('current_rate')}% ({traj})", FED_SCORES[traj], FRED_SRC,
                              fed.get("source_url") or "https://fred.stlouisfed.org/series/FEDFUNDS"))

    vixd = raw.get("vix") or {}
    vix = _num(vixd.get("vix")) if not vixd.get("error") else None
    if vix is None:
        missing.append("VIX")
    else:
        metrics.append(Metric("vix", "VIX", vix, f"{vix:.1f}", interp(vix, VIX_CURVE),
                              "CBOE VIX via Yahoo Finance", "https://finance.yahoo.com/quote/%5EVIX/"))

    score = _mean([m.score for m in metrics])
    return FactorScore("macro", score, len(metrics) / len(expected), metrics, missing,
                       note="FRED_API_KEY missing" if "error" in yc and "FRED" in str(yc.get("error")) else "",
                       source_url="https://fred.stlouisfed.org/series/T10Y2Y")


# ── Sentiment (news counts) ───────────────────────────────────────────

FULL_COVERAGE_ARTICLES = 5


def score_sentiment(news: dict | None) -> FactorScore:
    expected = ["news articles"]
    news = news or {}
    pos, neg, neu = (int(news.get(k) or 0) for k in ("positive", "negative", "neutral"))
    n = pos + neg + neu
    if news.get("error") or n == 0:
        return FactorScore("sentiment", None, 0.0, [], expected,
                           note=news.get("error", "no articles"))
    # Shrink toward neutral when few articles were found (+2 pseudo-count).
    score = 50 + 40 * (pos - neg) / (n + 2)
    arts = news.get("articles") or []
    url = next((a.get("url") for a in arts if a.get("url")), None)
    metrics = [Metric("news_counts", "Headline tone (keyword count)", f"{pos}/{neg}/{neu}",
                      f"{pos} positive / {neg} negative / {neu} neutral of {n}",
                      score, news.get("source", "Tavily news search"), url)]
    for a in arts[:3]:
        if a.get("title"):
            metrics.append(Metric("headline", "Headline", a["title"], a["title"][:90], None,
                                  "Tavily news search", a.get("url")))
    coverage = min(n / FULL_COVERAGE_ARTICLES, 1.0)
    missing = [] if coverage >= 1 else [f"only {n} articles (want {FULL_COVERAGE_ARTICLES})"]
    return FactorScore("sentiment", score, coverage, metrics, missing, source_url=url)


FACTOR_SCORERS = {
    "fundamental": lambda raw, t: score_fundamental(raw.get("fundamental"), t),
    "insider":     lambda raw, t: score_insider(raw.get("insider")),
    "macro":       lambda raw, t: score_macro(raw.get("macro")),
    "sentiment":   lambda raw, t: score_sentiment(raw.get("sentiment")),
}
