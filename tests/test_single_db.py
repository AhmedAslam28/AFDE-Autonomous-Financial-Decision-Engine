"""Every module reads and writes the ONE database at config.DB_PATH."""
import importlib
import os
import sqlite3
import subprocess
import sys

import config
from conftest import ROOT


def test_all_modules_write_to_the_configured_db(fresh_db, flask_app):
    from features.backtest import store_decision
    from features.alerts import register_alert
    from features.memory import store_analysis_memory
    from features.email_notifications import save_email_prefs, mark_reversal_notified
    from features.macro_regime import save_regime, MacroRegime
    from config import AgentSignal

    store_decision("AAPL", "BUY", 80, 100.0, 1, spy_price=400.0)
    register_alert("AAPL", "BUY", 100.0, 1)
    store_analysis_memory("AAPL", {"insider": AgentSignal("insider", 60, 100, "s")}, "BUY", 1)
    save_email_prefs(1, True, False, True, True)
    save_regime(MacroRegime.NEUTRAL, 50, "r", 15.0, "normal", "pausing")
    mark_reversal_notified(1, "AAPL", 7)
    flask_app.save_result({"mode": "single", "ticker": "AAPL", "decision": "BUY", "confidence": 80}, 1)

    conn = sqlite3.connect(fresh_db)
    for table in ("decision_outcomes", "price_alerts", "agent_memory", "email_prefs",
                  "macro_regime", "reversal_notifications", "analyses"):
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 1, table
    conn.close()


def test_no_module_keeps_its_own_db_path():
    for name in ("features.backtest", "features.alerts", "features.memory",
                 "features.email_notifications", "features.morning_brief", "features.macro_regime"):
        mod = importlib.import_module(name)
        assert not hasattr(mod, "DB_PATH"), f"{name} defines its own DB_PATH"
    src = open(os.path.join(ROOT, "app.py"), encoding="utf-8").read()
    assert "history.db" not in src and "/tmp/history.db" not in src


def test_default_path_and_env_override(tmp_path):
    env = {k: v for k, v in os.environ.items() if k != "DB_PATH"}
    out = subprocess.run([sys.executable, "-c", "import config; print(config.DB_PATH)"],
                         cwd=str(tmp_path), env={**env, "PYTHONPATH": ROOT},
                         capture_output=True, text=True, check=True).stdout.strip()
    assert out == os.path.join(ROOT, "data", "afde.db")
    custom = str(tmp_path / "x" / "y.db")
    out = subprocess.run([sys.executable, "-c", "import config; print(config.DB_PATH)"],
                         env={**env, "DB_PATH": custom, "PYTHONPATH": ROOT},
                         capture_output=True, text=True, check=True).stdout.strip()
    assert out == custom


def test_init_db_creates_missing_directory(tmp_path, monkeypatch):
    from db import init_db
    path = tmp_path / "nested" / "dir" / "afde.db"
    monkeypatch.setattr(config, "DB_PATH", str(path))
    init_db()
    assert path.exists()
    tables = {r[0] for r in sqlite3.connect(path).execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"users", "analyses", "decision_outcomes", "reversal_notifications"} <= tables
