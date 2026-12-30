"""Forward tracking: resolution at decision+30d using historical closes, vs SPY, HOLD excluded."""
import asyncio
import sqlite3
from datetime import date, datetime, timedelta

import pytest

import config
from db import connect, init_db
from features import backtest as bt


def make_closes(prices: dict):
    """prices: {ticker: {date: close}} → get_close(ticker, on_or_after, on_or_before)."""
    def get_close(ticker, on_or_after=None, on_or_before=None):
        series = sorted(prices.get(ticker, {}).items())
        if on_or_after:
            for d, px in series:
                if d >= on_or_after:
                    return d, px
            return None
        cands = [(d, px) for d, px in series if d <= on_or_before]
        return cands[-1] if cands else None
    return get_close


D0     = date(2024, 1, 2)
TARGET = D0 + timedelta(days=30)          # 2024-02-01 (Thursday)
WEEKEND_D0 = date(2024, 1, 4)             # +30 = 2024-02-03 (Saturday)
MONDAY = date(2024, 2, 5)
TODAY  = date(2024, 3, 1)


def test_buy_win_when_beating_spy():
    gc = make_closes({"AAA": {TARGET: 110.0}, "SPY": {TARGET: 105.0}})
    out = bt.resolve_one("AAA", "BUY", 100.0, 100.0, D0, gc, today=TODAY)
    assert out["return_30d"] == 10.0 and out["spy_return_30d"] == 5.0
    assert out["excess_return"] == 5.0 and out["outcome"] == "win"


def test_buy_loss_when_up_but_lagging_spy():
    gc = make_closes({"AAA": {TARGET: 103.0}, "SPY": {TARGET: 105.0}})
    out = bt.resolve_one("AAA", "BUY", 100.0, 100.0, D0, gc, today=TODAY)
    assert out["excess_return"] == -2.0 and out["outcome"] == "loss"


def test_sell_wins_when_lagging_spy_even_if_up():
    gc = make_closes({"AAA": {TARGET: 102.0}, "SPY": {TARGET: 105.0}})
    out = bt.resolve_one("AAA", "SELL", 100.0, 100.0, D0, gc, today=TODAY)
    assert out["excess_return"] == -3.0 and out["outcome"] == "win"


def test_hold_is_tracked_not_scored():
    gc = make_closes({"AAA": {TARGET: 120.0}, "SPY": {TARGET: 100.0}})
    assert bt.resolve_one("AAA", "HOLD", 100.0, 100.0, D0, gc, today=TODAY)["outcome"] == "hold"


def test_weekend_target_uses_first_trading_day_after():
    gc = make_closes({"AAA": {date(2024, 2, 2): 1.0, MONDAY: 110.0},
                      "SPY": {date(2024, 2, 2): 1.0, MONDAY: 100.0}})
    out = bt.resolve_one("AAA", "BUY", 100.0, 100.0, WEEKEND_D0, gc, today=TODAY)
    assert out["exit_date"] == MONDAY and out["return_30d"] == 10.0


def test_not_resolved_until_exit_close_is_final():
    gc = make_closes({"AAA": {TARGET: 110.0}, "SPY": {TARGET: 105.0}})
    assert bt.resolve_one("AAA", "BUY", 100.0, 100.0, D0, gc, today=TARGET) is None
    assert bt.resolve_one("AAA", "BUY", 100.0, 100.0, D0, make_closes({}), today=TODAY) is None


def test_missing_spy_entry_falls_back_to_historical_close():
    gc = make_closes({"AAA": {TARGET: 110.0}, "SPY": {D0: 200.0, TARGET: 210.0}})
    out = bt.resolve_one("AAA", "BUY", 100.0, None, D0, gc, today=TODAY)
    assert out["spy_return_30d"] == 5.0 and out["excess_return"] == 5.0


def _insert(ticker, decision, entry, spy_entry, d: date, user_id=1):
    conn = connect()
    conn.execute("INSERT INTO decision_outcomes (user_id,ticker,decision,confidence,price_at_decision,"
                 "outcome,decision_date,spy_price_at_decision) VALUES (?,?,?,?,?,'pending',?,?)",
                 (user_id, ticker, decision, 80, entry, datetime.combine(d, datetime.min.time()).isoformat(),
                  spy_entry))
    conn.commit(); conn.close()


def test_check_outcomes_and_stats_exclude_hold():
    gc = make_closes({
        "WIN": {TARGET: 110.0}, "LOSE": {TARGET: 100.0}, "SHRT": {TARGET: 95.0},
        "HLD": {TARGET: 150.0}, "SPY": {TARGET: 105.0},
    })
    _insert("WIN", "BUY", 100, 100, D0)     # +10 vs +5 → excess +5 win
    _insert("LOSE", "BUY", 100, 100, D0)    #  0 vs +5 → excess -5 loss
    _insert("SHRT", "SELL", 100, 100, D0)   # -5 vs +5 → excess -10 win
    _insert("HLD", "HOLD", 100, 100, D0)    # +50 → excess +45, not scored
    _insert("NEW", "BUY", 100, 100, TODAY - timedelta(days=3))   # not due yet

    n = asyncio.run(bt.check_outcomes(get_close=gc, today=TODAY))
    assert n == 4
    s = bt.get_accuracy_stats(1)
    assert s["total_resolved"] == 4 and s["pending"] == 1
    assert s["win_rate"] == pytest.approx(66.7)          # 2 of 3 directional; HOLD excluded
    assert s["buy_win_rate"] == 50.0 and s["sell_win_rate"] == 100.0
    assert s["buy_avg_excess"] == 0.0 and s["sell_avg_excess"] == -10.0
    assert s["hold_avg_excess"] == 45.0 and s["hold_count"] == 1
    assert s["benchmark"] == "SPY"
    # running again does not re-resolve
    assert asyncio.run(bt.check_outcomes(get_close=gc, today=TODAY)) == 0


def test_store_decision_keeps_entry_price_and_spy():
    bt.store_decision("aapl", "BUY", 77.0, 189.5, user_id=3, spy_price=500.0)
    row = connect().execute("SELECT ticker,price_at_decision,spy_price_at_decision,outcome "
                            "FROM decision_outcomes").fetchone()
    assert row == ("AAPL", 189.5, 500.0, "pending")


def test_legacy_outcomes_are_migrated_and_requeued(tmp_path, monkeypatch):
    path = str(tmp_path / "legacy.db")
    conn = sqlite3.connect(path)
    conn.execute("""CREATE TABLE decision_outcomes(id INTEGER PRIMARY KEY AUTOINCREMENT,
       user_id INTEGER DEFAULT 0,ticker TEXT NOT NULL,decision TEXT NOT NULL,
       confidence REAL,price_at_decision REAL,price_at_30d REAL,return_30d REAL,
       outcome TEXT DEFAULT 'pending',decision_date TEXT NOT NULL,outcome_date TEXT)""")
    conn.execute("INSERT INTO decision_outcomes VALUES (NULL,1,'X','BUY',90,100,120,20,'outperformed',"
                 "'2024-01-01T00:00:00','2024-03-01')")
    conn.commit(); conn.close()
    monkeypatch.setattr(config, "DB_PATH", path)
    init_db()
    cols = {r[1] for r in connect().execute("PRAGMA table_info(decision_outcomes)")}
    assert {"spy_return_30d", "excess_return"} <= cols
    assert connect().execute("SELECT outcome,return_30d FROM decision_outcomes").fetchone() == ("pending", None)
