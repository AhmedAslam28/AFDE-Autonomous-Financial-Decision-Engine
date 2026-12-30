"""
security.py — password hashing, secret key and admin helpers for app.py.

Passwords use werkzeug's salted hashes (scrypt/pbkdf2). Accounts created
before this change stored unsalted sha256 hex digests; those still log in once
and are re-hashed transparently on that successful login.
"""
from __future__ import annotations
import hashlib
import hmac
import logging
import os
import re
import secrets

from werkzeug.security import check_password_hash, generate_password_hash

logger = logging.getLogger(__name__)

_LEGACY_SHA256 = re.compile(r"^[0-9a-f]{64}$")


def hash_password(password: str) -> str:
    return generate_password_hash(password)


def is_legacy_hash(stored: str) -> bool:
    return bool(_LEGACY_SHA256.match(stored or ""))


def verify_password(stored: str, password: str) -> tuple[bool, bool]:
    """Returns (ok, needs_rehash). needs_rehash is True for legacy sha256 hashes."""
    if not stored:
        return False, False
    if is_legacy_hash(stored):
        digest = hashlib.sha256(password.encode()).hexdigest()
        ok = hmac.compare_digest(digest, stored)
        return ok, ok
    try:
        return check_password_hash(stored, password), False
    except (ValueError, TypeError):
        return False, False


def load_secret_key(app_env: str) -> str:
    """SECRET_KEY (or legacy FLASK_SECRET_KEY) is required in production.
    In development a random key is generated (sessions reset on restart)."""
    key = os.getenv("SECRET_KEY") or os.getenv("FLASK_SECRET_KEY")
    if key and key != "afde-change-in-prod":
        return key
    if app_env == "production":
        raise RuntimeError("SECRET_KEY must be set when APP_ENV=production.")
    logger.warning("SECRET_KEY not set — using a random development key "
                   "(sessions will not survive a restart). Set SECRET_KEY in .env.")
    return secrets.token_hex(32)


def admin_emails() -> set[str]:
    return {e.strip().lower() for e in os.getenv("ADMIN_EMAILS", "").split(",") if e.strip()}


def is_admin(user) -> bool:
    return bool(getattr(user, "is_authenticated", False)
                and (getattr(user, "email", "") or "").lower() in admin_emails())
