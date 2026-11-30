"""User accounts and login sessions for the web interface.

Stored through jira_agent.db (SQLite locally, Postgres when DATABASE_URL is set).
Passwords are never stored: only a scrypt hash. Session tokens are stored hashed too.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import time
from datetime import datetime, timezone

from jira_agent.db import INTEGRITY_ERRORS, Database

SESSION_HOURS = 12
MIN_PASSWORD_LENGTH = 10
USERNAME = re.compile(r"^[A-Za-z0-9._-]{2,40}$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    username       TEXT PRIMARY KEY,
    password_hash  TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    last_login     TEXT
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash  TEXT PRIMARY KEY,
    username    TEXT NOT NULL,
    expires_at  {float} NOT NULL
)
"""

# Makes a login attempt for an unknown user take as long as a real one.
_DUMMY_HASH = "scrypt$16384$8$1$" + "00" * 16 + "$" + "00" * 32


class AuthError(Exception):
    """An account action failed. The message is written for humans."""


def _db() -> Database:
    database = Database()
    database.ensure_schema("auth", SCHEMA)
    return database


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# ---- passwords -----------------------------------------------------------

def hash_password(password: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return f"scrypt$16384$8$1${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, n, r, p, salt_hex, digest_hex = stored.split("$")
        digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt_hex),
                                n=int(n), r=int(r), p=int(p), dklen=len(digest_hex) // 2)
        return hmac.compare_digest(digest.hex(), digest_hex)
    except (ValueError, TypeError):
        return False


def _check_password_rules(password: str) -> None:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise AuthError(f"Passwords must be at least {MIN_PASSWORD_LENGTH} characters.")


# ---- users ---------------------------------------------------------------

def add_user(username: str, password: str) -> None:
    username = username.strip()
    if not USERNAME.match(username):
        raise AuthError("Usernames can use letters, numbers, dots, dashes and underscores (2-40 characters).")
    _check_password_rules(password)
    with _db() as db:
        try:
            db.execute("INSERT INTO users (username, password_hash, created_at) VALUES (?, ?, ?)",
                       (username, hash_password(password), _now()))
        except INTEGRITY_ERRORS as exc:
            raise AuthError(f"A user called '{username}' already exists.") from exc


def set_password(username: str, password: str) -> None:
    _check_password_rules(password)
    with _db() as db:
        changed = db.execute("UPDATE users SET password_hash = ? WHERE username = ?",
                             (hash_password(password), username))
        if changed == 0:
            raise AuthError(f"No user called '{username}'.")
        db.execute("DELETE FROM sessions WHERE username = ?", (username,))  # log out everywhere


def remove_user(username: str) -> None:
    with _db() as db:
        removed = db.execute("DELETE FROM users WHERE username = ?", (username,))
        if removed == 0:
            raise AuthError(f"No user called '{username}'.")
        db.execute("DELETE FROM sessions WHERE username = ?", (username,))


def list_users() -> list[dict]:
    with _db() as db:
        return db.fetchall("SELECT username, created_at, last_login FROM users ORDER BY username")


def user_count() -> int:
    with _db() as db:
        row = db.fetchone("SELECT COUNT(*) AS n FROM users")
    return int(row["n"]) if row else 0


def authenticate(username: str, password: str) -> bool:
    username = username.strip()
    with _db() as db:
        row = db.fetchone("SELECT password_hash FROM users WHERE username = ?", (username,))
        if row is None:
            verify_password(password, _DUMMY_HASH)  # same timing as a real check
            return False
        if not verify_password(password, row["password_hash"]):
            return False
        db.execute("UPDATE users SET last_login = ? WHERE username = ?", (_now(), username))
        return True


# ---- sessions ------------------------------------------------------------

def create_session(username: str) -> str:
    token = secrets.token_urlsafe(32)
    with _db() as db:
        db.execute("DELETE FROM sessions WHERE expires_at < ?", (time.time(),))
        db.execute("INSERT INTO sessions (token_hash, username, expires_at) VALUES (?, ?, ?)",
                   (_token_hash(token), username.strip(), time.time() + SESSION_HOURS * 3600))
    return token


def session_user(token: str | None) -> str | None:
    if not token:
        return None
    with _db() as db:
        row = db.fetchone("SELECT username, expires_at FROM sessions WHERE token_hash = ?",
                          (_token_hash(token),))
    if row is None or row["expires_at"] < time.time():
        return None
    return row["username"]


def end_session(token: str | None) -> None:
    if token:
        with _db() as db:
            db.execute("DELETE FROM sessions WHERE token_hash = ?", (_token_hash(token),))
