"""
features/backtest.py — FORWARD TRACKING of live verdicts vs SPY.

(Module and route names kept as "backtest" for compatibility; this is not a
backtest. LLM-based verdicts cannot be fairly backtested on past dates, because
the model's training data already "knows" what happened next. The only honest
evaluation is forward: record each verdict when it is made and score it later.)

  1. At decision time store the ticker price (and SPY's) — store_decision().
  2. Resolve at the close on decision_date + 30 calendar days, or the first
     trading day after, using HISTORICAL daily closes — so it does not matter
     when (or how late) the job runs.
  3. excess = ticker 30d return − SPY 30d return over the same window.
     BUY wins if excess > 0, SELL wins if excess < 0.
     HOLD is tracked but excluded from the win rate.
"""
from __future__ import annotations
import asyncio, logging, os, sys
from datetime import date, datetime, timedelta
from typing import Callable

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from db import connect

logger = logging.getLogger(__name__)

HORIZON_DAYS = 30
BENCHMARK    = "SPY"

# get_close(ticker, on_or_after: date | None, on_or_before: date | None)
#   → (trading_date, close) or None
CloseFn = Callable[[str, "date | None", "date | None"], "tuple[date, float] | None"]


def store_decision(ticker: str, decision: str, confidence: float,
                   price: float, user_id: int = 0, spy_price: float | None = None) -> None:
    """Record a verdict with the entry price at decision time."""
    if not price or not ticker or decision not in ("BUY","HOLD","SELL"):
        return
    conn = connect()
    conn.execute(
        "INSERT INTO decision_outcomes (user_id,ticker,decision,confidence,price_at_decision,"
        "outcome,decision_date,spy_price_at_decision) VALUES (?,?,?,?,?,'pending',?,?)",
        (user_id, ticker.upper(), decision, confidence, price, datetime.now().isoformat(), spy_price))
    conn.commit(); conn.close()


def yf_close(ticker: str, on_or_after: date | None = None,
             on_or_before: date | None = None) -> tuple[date, float] | None:
    """Historical daily close via yfinance: first close on/after a date, or last on/before."""
    import yfinance as yf
    if on_or_after:
        hist = yf.Ticker(ticker).history(start=on_or_after.isoformat(),
                                         end=(on_or_after + timedelta(days=10)).isoformat(),
                                         auto_adjust=False)
        if hist.empty: return None
        return hist.index[0].date(), float(hist["Close"].iloc[0])
    hist = yf.Ticker(ticker).history(start=(on_or_before - timedelta(days=10)).isoformat(),
                                     end=(on_or_before + timedelta(days=1)).isoformat(),
                                     auto_adjust=False)
    if hist.empty: return None
    return hist.index[-1].date(), float(hist["Close"].iloc[-1])


def classify(decision: str, excess: float) -> str:
    """win / loss for BUY and SELL; 'hold' (excluded from win rate) for HOLD."""
    if decision == "BUY":  return "win" if excess > 0 else "loss"
    if decision == "SELL": return "win" if excess < 0 else "loss"
    return "hold"


def resolve_one(ticker: str, decision: str, entry: float, spy_entry: float | None,
                decision_date: date, get_close: CloseFn, today: date | None = None) -> dict | None:
    """
    Compute the outcome for one decision. Returns None if the exit close is not
    final yet (exit day is today or later) or data is missing.
    """
    today  = today or date.today()
    target = decision_date + timedelta(days=HORIZON_DAYS)
    exit_px = get_close(ticker, target, None)
    if not exit_px or not entry:
        return None
    exit_date, exit_close = exit_px
    if exit_date >= today:   # today's bar may still be intraday
        return None
    spy_exit = get_close(BENCHMARK, exit_date, None)
    if spy_entry is None:   # older rows: SPY close on/before the decision date
        se = get_close(BENCHMARK, None, decision_date)
        spy_entry = se[1] if se else None
    if not spy_exit or not spy_entry or spy_exit[0] != exit_date:
        return None
    ret     = (exit_close - entry) / entry * 100
    spy_ret = (spy_exit[1] - spy_entry) / spy_entry * 100
    excess  = ret - spy_ret
    return {
        "exit_date": exit_date, "price_at_30d": round(exit_close, 4),
        "return_30d": round(ret, 2), "spy_price_at_decision": spy_entry,
        "spy_price_at_30d": round(spy_exit[1], 4), "spy_return_30d": round(spy_ret, 2),
        "excess_return": round(excess, 2), "outcome": classify(decision, excess),
    }


async def check_outcomes(get_close: CloseFn | None = None, today: date | None = None) -> int:
    """Resolve every pending decision whose 30-day exit close is now available."""
    get_close = get_close or yf_close
    today  = today or date.today()
    cutoff = (datetime.combine(today, datetime.min.time()) - timedelta(days=HORIZON_DAYS)).isoformat()
    conn   = connect()
    pending = conn.execute(
        "SELECT id,ticker,decision,price_at_decision,spy_price_at_decision,decision_date "
        "FROM decision_outcomes WHERE outcome='pending' AND decision_date<?", (cutoff,)).fetchall()
    conn.close()
    resolved = 0
    loop = asyncio.get_running_loop()
    for rid, ticker, decision, entry, spy_entry, ddate in pending:
        try:
            d = datetime.fromisoformat(ddate).date()
            out = await loop.run_in_executor(
                None, resolve_one, ticker, decision, entry, spy_entry, d, get_close, today)
            if not out:
                continue
            conn = connect()
            conn.execute(
                "UPDATE decision_outcomes SET price_at_30d=?,return_30d=?,spy_price_at_decision=?,"
                "spy_price_at_30d=?,spy_return_30d=?,excess_return=?,outcome=?,outcome_date=? WHERE id=?",
                (out["price_at_30d"], out["return_30d"], out["spy_price_at_decision"],
                 out["spy_price_at_30d"], out["spy_return_30d"], out["excess_return"],
                 out["outcome"], out["exit_date"].isoformat(), rid))
            conn.commit(); conn.close(); resolved += 1
        except Exception:
            logger.exception("Forward tracking: could not resolve decision %s (%s)", rid, ticker)
    if resolved:
        logger.info("Forward tracking: resolved %d decision(s)", resolved)
    return resolved


def get_accuracy_stats(user_id: int = 0) -> dict:
    conn = connect()
    rows = conn.execute(
        "SELECT decision,return_30d,spy_return_30d,excess_return,outcome,confidence,ticker,decision_date "
        "FROM decision_outcomes WHERE user_id=? AND outcome!='pending' AND excess_return IS NOT NULL "
        "ORDER BY decision_date DESC", (user_id,)).fetchall()
    pending = conn.execute(
        "SELECT COUNT(*) FROM decision_outcomes WHERE user_id=? AND outcome='pending'",
        (user_id,)).fetchone()[0]
    conn.close()
    if not rows:
        return {"total_resolved":0,"pending":pending,"benchmark":BENCHMARK,
                "message":"No resolved verdicts yet — each verdict is scored against SPY "
                          f"{HORIZON_DAYS} days after it was made."}
    by: dict = {"BUY":[],"HOLD":[],"SELL":[]}
    recent = []
    for dec,ret,spy,exc,outcome,conf,ticker,ddate in rows:
        by.setdefault(dec, []).append({"ret":ret,"excess":exc,"outcome":outcome})
        recent.append({"ticker":ticker,"decision":dec,"return_30d":ret,"spy_return_30d":spy,
                       "excess_return":exc,"outcome":outcome,"confidence":conf,"date":ddate[:10]})
    def _avg(xs): return round(sum(xs)/len(xs),2) if xs else None
    def _win(rs): return round(sum(1 for r in rs if r["outcome"]=="win")/len(rs)*100,1) if rs else None
    directional = by["BUY"] + by["SELL"]
    return {
        "benchmark":          BENCHMARK,
        "horizon_days":       HORIZON_DAYS,
        "total_resolved":     len(rows),   "pending": pending,
        "win_rate":           _win(directional),          # BUY + SELL only; HOLD excluded
        "buy_win_rate":       _win(by["BUY"]),  "sell_win_rate": _win(by["SELL"]),
        "buy_count":          len(by["BUY"]),   "hold_count": len(by["HOLD"]),
        "sell_count":         len(by["SELL"]),
        "buy_avg_excess":     _avg([r["excess"] for r in by["BUY"]]),
        "sell_avg_excess":    _avg([r["excess"] for r in by["SELL"]]),
        "hold_avg_excess":    _avg([r["excess"] for r in by["HOLD"]]),
        "buy_avg_return":     _avg([r["ret"] for r in by["BUY"]]),
        "sell_avg_return":    _avg([r["ret"] for r in by["SELL"]]),
        "hold_avg_return":    _avg([r["ret"] for r in by["HOLD"]]),
        "recent_outcomes":    recent[:10],
    }


def get_pending_decisions(user_id: int = 0) -> list[dict]:
    conn = connect()
    rows = conn.execute(
        "SELECT ticker,decision,confidence,price_at_decision,decision_date "
        "FROM decision_outcomes WHERE user_id=? AND outcome='pending' ORDER BY decision_date DESC LIMIT 20",
        (user_id,)).fetchall()
    conn.close()
    return [{"ticker":r[0],"decision":r[1],"confidence":r[2],"entry_price":r[3],"date":r[4][:10],
             "resolves_on":(datetime.fromisoformat(r[4]).date()+timedelta(days=HORIZON_DAYS)).isoformat()}
            for r in rows]
