"""Password hashing + legacy migration, admin routes, alert ownership, CSRF, secret key."""
import hashlib
import re

import pytest

from conftest import login, make_user
from db import connect
from security import hash_password, verify_password, load_secret_key, is_legacy_hash


# ── password hashing ──────────────────────────────────────────────────

def test_hash_is_salted_and_verifies():
    h1, h2 = hash_password("s3cret-pass"), hash_password("s3cret-pass")
    assert h1 != h2 and not is_legacy_hash(h1)
    assert verify_password(h1, "s3cret-pass") == (True, False)
    assert verify_password(h1, "wrong") == (False, False)


def test_legacy_sha256_verifies_and_requests_rehash():
    legacy = hashlib.sha256(b"old-password").hexdigest()
    assert verify_password(legacy, "old-password") == (True, True)
    assert verify_password(legacy, "nope") == (False, False)
    assert verify_password("", "x") == (False, False)


def test_login_migrates_legacy_hash(flask_app):
    conn = connect()
    conn.execute("INSERT INTO users VALUES (NULL,'legacy','legacy@example.com',?,datetime('now'))",
                 (hashlib.sha256(b"old-password").hexdigest(),))
    conn.commit(); conn.close()
    client = flask_app.app.test_client()

    assert login(client, "legacy", "wrong").status_code == 200          # stays on login page
    stored = connect().execute("SELECT password FROM users WHERE username='legacy'").fetchone()[0]
    assert is_legacy_hash(stored)                                        # untouched on failure

    r = login(client, "legacy", "old-password")
    assert r.status_code == 302
    stored = connect().execute("SELECT password FROM users WHERE username='legacy'").fetchone()[0]
    assert not is_legacy_hash(stored) and verify_password(stored, "old-password") == (True, False)


def test_register_stores_werkzeug_hash(flask_app):
    client = flask_app.app.test_client()
    r = client.post("/register", data={"username": "bob", "email": "bob@example.com",
                                       "password": "long-enough-pw"})
    assert r.status_code == 302
    stored = connect().execute("SELECT password FROM users WHERE username='bob'").fetchone()[0]
    assert stored.startswith(("scrypt:", "pbkdf2:"))


# ── secret key ────────────────────────────────────────────────────────

def test_secret_key_required_in_production(monkeypatch):
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.delenv("FLASK_SECRET_KEY", raising=False)
    with pytest.raises(RuntimeError):
        load_secret_key("production")
    k1, k2 = load_secret_key("development"), load_secret_key("development")
    assert len(k1) == 64 and k1 != k2
    monkeypatch.setenv("FLASK_SECRET_KEY", "afde-change-in-prod")       # old default rejected
    with pytest.raises(RuntimeError):
        load_secret_key("production")


# ── admin-only routes ─────────────────────────────────────────────────

@pytest.mark.parametrize("path", ["/test_brief", "/backtest/resolve"])
def test_admin_routes_require_login_and_admin(flask_app, monkeypatch, path):
    called = []

    async def fake_brief():
        called.append("brief"); return {"emails_sent": 0}

    async def fake_resolve():
        called.append("resolve"); return 0

    monkeypatch.setattr(flask_app, "send_morning_brief", fake_brief)
    monkeypatch.setattr(flask_app, "check_outcomes", fake_resolve)
    client = flask_app.app.test_client()

    assert client.post(path).status_code == 401                         # anonymous

    make_user("eve")
    login(client, "eve")
    monkeypatch.setenv("ADMIN_EMAILS", "boss@example.com")
    assert client.post(path).status_code == 403                         # logged in, not admin
    assert called == []

    make_user("boss", email="Boss@Example.com")
    client2 = flask_app.app.test_client()
    login(client2, "boss")
    r = client2.post(path)
    assert r.status_code == 200 and len(called) == 1


# ── ownership ─────────────────────────────────────────────────────────

def test_alert_dismiss_and_notification_read_check_ownership(flask_app):
    from features.alerts import register_alert
    a_id, b_id = make_user("alice"), make_user("mallory")
    register_alert("AAPL", "BUY", 100.0, a_id)
    alert_id = connect().execute("SELECT id FROM price_alerts WHERE user_id=?", (a_id,)).fetchone()[0]
    conn = connect()
    nid = conn.execute("INSERT INTO alert_notifications VALUES (NULL,?,?,?,0,datetime('now'))",
                       (a_id, "AAPL", "msg")).lastrowid
    conn.commit(); conn.close()

    anon = flask_app.app.test_client()
    assert anon.post(f"/alerts/dismiss/{alert_id}").status_code == 401

    mallory = flask_app.app.test_client(); login(mallory, "mallory")
    assert mallory.post(f"/alerts/dismiss/{alert_id}").status_code == 404
    assert mallory.post(f"/notifications/read/{nid}").status_code == 404
    status = connect().execute("SELECT status FROM price_alerts WHERE id=?", (alert_id,)).fetchone()[0]
    assert status == "active"
    assert connect().execute("SELECT read FROM alert_notifications WHERE id=?", (nid,)).fetchone()[0] == 0

    alice = flask_app.app.test_client(); login(alice, "alice")
    assert alice.post(f"/alerts/dismiss/{alert_id}").status_code == 200
    assert alice.post(f"/notifications/read/{nid}").status_code == 200
    status = connect().execute("SELECT status FROM price_alerts WHERE id=?", (alert_id,)).fetchone()[0]
    assert status == "dismissed"


def test_guest_does_not_see_shared_history(flask_app):
    from app import save_result
    save_result({"mode": "single", "ticker": "TSLA", "decision": "BUY", "confidence": 80}, user_id=0)
    assert flask_app.app.test_client().get("/history").get_json() == []


def test_watchlist_rejects_script_tickers(flask_app):
    make_user("alice")
    c = flask_app.app.test_client(); login(c, "alice")
    assert c.post("/watchlist/add", json={"ticker": "<img src=x onerror=alert(1)>"}).status_code == 400
    assert c.post("/watchlist/add", json={"ticker": "brk-b"}).get_json()["ticker"] == "BRK-B"


# ── CSRF ──────────────────────────────────────────────────────────────

def test_csrf_enforced_on_json_and_forms(flask_app):
    flask_app.app.config["WTF_CSRF_ENABLED"] = True
    make_user("alice")
    c = flask_app.app.test_client()

    # login form without token is rejected
    r = c.post("/login", data={"username": "alice", "password": "correct-horse-1"})
    assert r.status_code == 400

    page = c.get("/login").get_data(as_text=True)
    token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
    r = c.post("/login", data={"username": "alice", "password": "correct-horse-1", "csrf_token": token})
    assert r.status_code == 302

    # JSON API without the X-CSRFToken header is rejected
    r = c.post("/watchlist/add", json={"ticker": "AAPL"})
    assert r.status_code == 400 and "CSRF" in r.get_json()["error"]

    index = c.get("/").get_data(as_text=True)
    token = re.search(r'<meta name="csrf-token" content="([^"]+)"', index).group(1)
    r = c.post("/watchlist/add", json={"ticker": "AAPL"}, headers={"X-CSRFToken": token})
    assert r.status_code == 200


def test_rate_limit_and_daily_cap(flask_app, monkeypatch):
    flask_app.limiter.enabled = True
    monkeypatch.setattr(flask_app, "ANALYSIS_RATE_LIMIT", "2 per minute")
    calls = []

    async def fake_run(goal, **kw):
        calls.append(goal)
        return {"mode": "single", "ticker": "X", "decision": "HOLD", "confidence": 50, "goal": goal}

    monkeypatch.setattr(flask_app, "run_afde", fake_run)
    make_user("alice")
    c = flask_app.app.test_client(); login(c, "alice")
    codes = [c.post("/analyse", json={"goal": "Should I buy X?"}).status_code for _ in range(3)]
    assert codes == [200, 200, 429]

    flask_app.limiter.reset()
    monkeypatch.setattr(flask_app, "ANALYSIS_RATE_LIMIT", "100 per minute")
    monkeypatch.setattr(flask_app, "DAILY_ANALYSIS_CAP", 2)      # 2 already saved today
    r = c.post("/analyse", json={"goal": "Should I buy X?"})
    assert r.status_code == 429 and "Daily" in r.get_json()["error"]
    assert len(calls) == 2
