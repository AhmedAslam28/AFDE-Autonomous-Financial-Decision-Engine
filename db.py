"""
db.py — the single SQLite database used by the web app, the worker and all
feature modules.

The path comes from config.DB_PATH (env DB_PATH, default ./data/afde.db) and is
read at call time, so tests can point every module at a temporary file by
setting config.DB_PATH. init_db() creates the directory and all tables and is
called on startup by app.py and worker.py.
"""
from __future__ import annotations
import logging
import os
import sqlite3

import config

logger = logging.getLogger(__name__)


def connect() -> sqlite3.Connection:
    """Open a connection to the shared database (creating its directory)."""
    path = config.DB_PATH
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # timeout: web and worker are separate processes writing the same file.
    return sqlite3.connect(path, timeout=30)


_SCHEMA = [
    """CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY AUTOINCREMENT,
       username TEXT UNIQUE NOT NULL,email TEXT UNIQUE NOT NULL,
       password TEXT NOT NULL,created TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS analyses(id INTEGER PRIMARY KEY AUTOINCREMENT,
       user_id INTEGER DEFAULT 0,ticker TEXT,goal TEXT,decision TEXT,
       confidence REAL,mode TEXT,loops_run INTEGER,
       has_document INTEGER DEFAULT 0,doc_filename TEXT,
       result_json TEXT,created TEXT)""",
    """CREATE TABLE IF NOT EXISTS watchlist(id INTEGER PRIMARY KEY AUTOINCREMENT,
       user_id INTEGER NOT NULL,ticker TEXT NOT NULL,added TEXT NOT NULL,
       UNIQUE(user_id,ticker))""",
    """CREATE TABLE IF NOT EXISTS user_profiles(user_id INTEGER PRIMARY KEY,
       investor_type TEXT DEFAULT 'general',sectors_interest TEXT DEFAULT '[]',
       has_portfolio INTEGER DEFAULT 0,onboarding_done INTEGER DEFAULT 0,updated TEXT)""",
    """CREATE TABLE IF NOT EXISTS price_alerts(id INTEGER PRIMARY KEY AUTOINCREMENT,
       user_id INTEGER DEFAULT 0,ticker TEXT NOT NULL,decision TEXT NOT NULL,
       analysis_price REAL NOT NULL,alert_threshold REAL NOT NULL,
       current_price REAL,status TEXT DEFAULT 'active',triggered_at TEXT,created TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS alert_notifications(id INTEGER PRIMARY KEY AUTOINCREMENT,
       user_id INTEGER DEFAULT 0,ticker TEXT NOT NULL,message TEXT NOT NULL,
       read INTEGER DEFAULT 0,created TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS agent_memory(id INTEGER PRIMARY KEY AUTOINCREMENT,
       ticker TEXT NOT NULL,user_id INTEGER DEFAULT 0,agent TEXT NOT NULL,
       score REAL,confidence REAL,summary TEXT,data_points TEXT,
       source TEXT,decision TEXT,created TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS macro_regime(id INTEGER PRIMARY KEY,
       regime TEXT NOT NULL,confidence REAL NOT NULL,reasoning TEXT,
       vix REAL,yield_curve TEXT,fed_stance TEXT,updated TEXT NOT NULL)""",
    # Forward tracking: price at decision vs close ~30 calendar days later, vs SPY.
    """CREATE TABLE IF NOT EXISTS decision_outcomes(id INTEGER PRIMARY KEY AUTOINCREMENT,
       user_id INTEGER DEFAULT 0,ticker TEXT NOT NULL,decision TEXT NOT NULL,
       confidence REAL,price_at_decision REAL,price_at_30d REAL,return_30d REAL,
       outcome TEXT DEFAULT 'pending',decision_date TEXT NOT NULL,outcome_date TEXT,
       spy_price_at_decision REAL,spy_price_at_30d REAL,spy_return_30d REAL,
       excess_return REAL)""",
    """CREATE TABLE IF NOT EXISTS email_prefs(
       user_id INTEGER PRIMARY KEY,
       email_verdict INTEGER DEFAULT 1,
       email_morning INTEGER DEFAULT 1,
       email_signout INTEGER DEFAULT 1,
       email_alerts  INTEGER DEFAULT 1)""",
    # One row per (user, ticker, latest analysis) reversal already notified.
    """CREATE TABLE IF NOT EXISTS reversal_notifications(id INTEGER PRIMARY KEY AUTOINCREMENT,
       user_id INTEGER NOT NULL,ticker TEXT NOT NULL,analysis_id INTEGER NOT NULL,
       created TEXT NOT NULL,UNIQUE(user_id,ticker,analysis_id))""",
    "CREATE INDEX IF NOT EXISTS idx_mem_ticker ON agent_memory(ticker)",
    "CREATE INDEX IF NOT EXISTS idx_mem_user   ON agent_memory(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_pw_ticker  ON price_alerts(ticker)",
    "CREATE INDEX IF NOT EXISTS idx_an_user_ticker ON analyses(user_id,ticker)",
]

# Columns added after the first release; added in place on older databases.
_MIGRATIONS = {
    "decision_outcomes": {
        "spy_price_at_decision": "REAL",
        "spy_price_at_30d":      "REAL",
        "spy_return_30d":        "REAL",
        "excess_return":         "REAL",
    },
}


def _migrate(conn: sqlite3.Connection) -> None:
    for table, cols in _MIGRATIONS.items():
        existing = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        added = False
        for col, typ in cols.items():
            if col not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
                added = True
        if table == "decision_outcomes" and added:
            # Old rows were "resolved" with the price on the day the job ran and
            # no benchmark. Re-queue them; resolution now uses historical closes.
            n = conn.execute(
                "UPDATE decision_outcomes SET outcome='pending',price_at_30d=NULL,"
                "return_30d=NULL,outcome_date=NULL WHERE outcome!='pending'").rowcount
            if n:
                logger.info("Re-queued %d legacy tracked decisions for re-resolution", n)


def init_db() -> None:
    """Create the data directory, all tables and run column migrations."""
    conn = connect()
    try:
        # WAL lets the web process read while the worker writes.
        conn.execute("PRAGMA journal_mode=WAL")
        for stmt in _SCHEMA:
            conn.execute(stmt)
        _migrate(conn)
        conn.commit()
    finally:
        conn.close()
    logger.info("Database ready at %s", config.DB_PATH)
