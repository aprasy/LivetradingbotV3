"""
web_app/web_auth.py — Web-app authentication (separate from broker login).
Uses bcrypt-hashed credentials stored in .env.

Supports multiple users via WEB_USERS env var (format: user1:hash1,user2:hash2)
or legacy single-user WEB_USERNAME / WEB_PASSWORD_HASH for backward compatibility.
"""

import os
import uuid
import bcrypt
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
from dotenv import load_dotenv

# Load .env from the project root (two levels up from this file)
_env_path = os.path.join(os.path.dirname(__file__), "..", ".env")
load_dotenv(dotenv_path=_env_path)

SECRET_KEY = os.getenv("SECRET_KEY", os.urandom(32).hex())

COOKIE_NAME = "charticks_session"
MAX_AGE     = 86400  # 24 hours

_serializer = URLSafeTimedSerializer(SECRET_KEY)

# ── User registry ─────────────────────────────────────────────────────────────
# Supports multi-user via WEB_USERS="user1:hash1,user2:hash2"
# Falls back to legacy WEB_USERNAME / WEB_PASSWORD_HASH
_users: dict[str, str] = {}

_web_users_str = os.getenv("WEB_USERS", "")
if _web_users_str:
    for _entry in _web_users_str.split(","):
        _parts = _entry.strip().split(":", 1)
        if len(_parts) == 2:
            _users[_parts[0].strip()] = _parts[1].strip()

if not _users:
    _u = os.getenv("WEB_USERNAME", "admin")
    _h = os.getenv("WEB_PASSWORD_HASH", "")
    if _u and _h:
        _users[_u] = _h

# Kept for backward compat (used in main_app.py import)
WEB_USERNAME = next(iter(_users), "admin")

# Maps signed token → stable session_id (UUID string).
_token_to_session: dict[str, str] = {}

# Tracks usernames that currently have an active web session.
_active_usernames: set[str] = set()


def is_user_active(username: str) -> bool:
    return username in _active_usernames


def mark_user_active(username: str):
    _active_usernames.add(username)


def mark_user_inactive(username: str):
    _active_usernames.discard(username)


def verify_password(username: str, plain: str) -> bool:
    h = _users.get(username, "")
    if not h:
        return False
    try:
        return bcrypt.checkpw(plain.encode(), h.encode())
    except Exception:
        return False


def create_session_token(username: str) -> str:
    return _serializer.dumps(username)


def verify_session_token(token: str) -> str | None:
    """Return username if token is valid and not expired, else None."""
    try:
        return _serializer.loads(token, max_age=MAX_AGE)
    except (BadSignature, SignatureExpired):
        return None


def get_or_create_session_id(token: str) -> str:
    """Return the stable session_id for a valid signed token."""
    if token not in _token_to_session:
        _token_to_session[token] = str(uuid.uuid4())
    return _token_to_session[token]


def invalidate_token(token: str):
    """Remove a token from the in-memory store (logout)."""
    _token_to_session.pop(token, None)


def hash_password(plain: str) -> str:
    """Utility to pre-hash a password for storing in .env."""
    return bcrypt.hashpw(plain.encode(), bcrypt.gensalt()).decode()
