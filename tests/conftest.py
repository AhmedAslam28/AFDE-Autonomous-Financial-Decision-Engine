"""
Shared test setup. Tests are fully offline:
  - environment is set BEFORE any app module is imported (dummy keys, temp DB)
  - outbound sockets / DNS are blocked (loopback stays allowed for asyncio)
  - every test gets its own empty SQLite file via config.DB_PATH
"""
import os
import socket
import sys
import tempfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_SESSION_DIR = tempfile.mkdtemp(prefix="afde-tests-")
os.environ.update({
    "DB_PATH":         os.path.join(_SESSION_DIR, "session.db"),
    "OPENAI_API_KEY":  "sk-test-dummy",
    "SECRET_KEY":      "test-secret",
    "APP_ENV":         "development",
    "SMTP_USER":       "",
    "SMTP_PASS":       "",
    "TAVILY_API_KEY":  "",
    "FRED_API_KEY":    "",
    "RUN_SCHEDULER_IN_WEB": "0",
    "SEC_USER_AGENT":  "AFDE-tests tests@example.com",
})

FIXTURES = os.path.join(ROOT, "tests", "fixtures")

_LOOPBACK = {"127.0.0.1", "::1", "localhost", "0.0.0.0"}
_real_connect     = socket.socket.connect
_real_getaddrinfo = socket.getaddrinfo


def _guarded_connect(self, address):
    host = address[0] if isinstance(address, tuple) else address
    if host not in _LOOPBACK:
        raise RuntimeError(f"Network access blocked in tests: {address!r}")
    return _real_connect(self, address)


def _guarded_getaddrinfo(host, *a, **kw):
    if host not in _LOOPBACK and host is not None:
        raise RuntimeError(f"DNS blocked in tests: {host!r}")
    return _real_getaddrinfo(host, *a, **kw)


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    monkeypatch.setattr(socket.socket, "connect", _guarded_connect)
    monkeypatch.setattr(socket, "getaddrinfo", _guarded_getaddrinfo)
    yield


@pytest.fixture(autouse=True)
def fresh_db(tmp_path, monkeypatch):
    """Point every module at a fresh, initialised database for each test."""
    import config
    from db import init_db
    path = str(tmp_path / "afde.db")
    monkeypatch.setattr(config, "DB_PATH", path)
    init_db()
    return path


def fixture_text(name: str) -> str:
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as f:
        return f.read()


@pytest.fixture
def flask_app(monkeypatch):
    import app as app_module
    app_module.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
    app_module.limiter.enabled = False
    yield app_module
    app_module.app.config["WTF_CSRF_ENABLED"] = True
    app_module.limiter.enabled = True


def make_user(username="alice", email=None, password="correct-horse-1") -> int:
    from db import connect
    from security import hash_password
    conn = connect()
    cur = conn.execute("INSERT INTO users VALUES (NULL,?,?,?,datetime('now'))",
                       (username, email or f"{username}@example.com", hash_password(password)))
    conn.commit(); conn.close()
    return cur.lastrowid


def login(client, username="alice", password="correct-horse-1"):
    return client.post("/login", data={"username": username, "password": password})
