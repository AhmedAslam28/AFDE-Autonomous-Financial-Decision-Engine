"""Signal reversal: latest two analyses by id, any number of agents, never notified twice."""
import asyncio
import json

from conftest import make_user
from db import connect
from features import email_notifications as en


def _save(uid, ticker, decision, factors: dict | None):
    result = {"mode": "single", "ticker": ticker, "decision": decision}
    if factors is not None:
        result["scorecard"] = {"factors": {n: {"score": s} for n, s in factors.items()}}
    conn = connect()
    cur = conn.execute("INSERT INTO analyses VALUES (NULL,?,?,?,?,?,?,?,?,?,?,datetime('now'))",
                       (uid, ticker, "", decision, 70, "single", 1, 0, "", json.dumps(result)))
    conn.commit(); conn.close()
    return cur.lastrowid


def test_three_agent_reversal_detected_once():
    uid = make_user("alice")
    _save(uid, "NVDA", "BUY", {"fundamental": 70, "insider": 60, "macro": 55})
    latest = _save(uid, "NVDA", "BUY", {"fundamental": 40, "insider": 62, "macro": 55})

    rv = en.detect_signal_reversal("nvda", uid)
    assert rv["analysis_id"] == latest and rv["decision_change"] is None
    assert [r["agent"] for r in rv["reversals"]] == ["fundamental"]
    assert rv["reversals"][0]["delta"] == -30

    en.mark_reversal_notified(uid, "NVDA", latest)
    assert en.detect_signal_reversal("NVDA", uid) is None            # not re-sent

    newer = _save(uid, "NVDA", "SELL", {"fundamental": 38, "insider": 20, "macro": 55})
    rv = en.detect_signal_reversal("NVDA", uid)
    assert rv["analysis_id"] == newer and rv["decision_change"] == ("BUY", "SELL")
    assert [r["agent"] for r in rv["reversals"]] == ["insider"]


def test_no_reversal_for_small_moves_or_single_analysis():
    uid = make_user("bob")
    _save(uid, "MSFT", "HOLD", {"fundamental": 50, "insider": 50})
    assert en.detect_signal_reversal("MSFT", uid) is None
    _save(uid, "MSFT", "HOLD", {"fundamental": 60, "insider": 45})
    assert en.detect_signal_reversal("MSFT", uid) is None


def test_other_users_and_modes_are_ignored():
    a, b = make_user("a"), make_user("b")
    _save(a, "AMD", "BUY", {"insider": 80})
    _save(b, "AMD", "SELL", {"insider": 10})
    assert en.detect_signal_reversal("AMD", a) is None


def test_legacy_rows_without_scorecard_use_decision_change():
    uid = make_user("carol")
    _save(uid, "TSLA", "BUY", None)
    _save(uid, "TSLA", "HOLD", None)
    rv = en.detect_signal_reversal("TSLA", uid)
    assert rv["decision_change"] == ("BUY", "HOLD") and rv["reversals"] == []


def test_morning_brief_notifies_reversal_only_once(monkeypatch):
    import yfinance

    class FakeTicker:
        def __init__(self, t): self.info = {"regularMarketChangePercent": 0.001, "currentPrice": 10,
                                            "longName": t}
    monkeypatch.setattr(yfinance, "Ticker", FakeTicker)
    sent = []
    monkeypatch.setattr(en, "send_email", lambda to, subj, html: sent.append((to, subj)) or True)

    uid = make_user("dave")
    conn = connect()
    conn.execute("INSERT INTO watchlist VALUES (NULL,?,?,datetime('now'))", (uid, "NVDA"))
    conn.commit(); conn.close()
    _save(uid, "NVDA", "BUY", {"fundamental": 70, "insider": 60, "macro": 55})
    _save(uid, "NVDA", "HOLD", {"fundamental": 40, "insider": 60, "macro": 55})

    first = asyncio.run(en.send_morning_brief())
    second = asyncio.run(en.send_morning_brief())
    assert first["emails_sent"] == 1 and second["emails_sent"] == 0
    notes = connect().execute("SELECT message FROM alert_notifications WHERE user_id=?", (uid,)).fetchall()
    assert len(notes) == 1 and "verdict BUY → HOLD" in notes[0][0]
