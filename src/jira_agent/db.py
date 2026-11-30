"""One database layer for both SQLite (local) and Postgres (hosted, e.g. Neon).

- DATABASE_URL set   -> Postgres (one shared connection, auto-reconnect)
- DATABASE_URL unset -> SQLite file data/audit.db

Write SQL with ? placeholders; they are converted for Postgres automatically.
Write schemas with {id} and {float} for the column types that differ.
"""

from __future__ import annotations

import os
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any, Callable

SQLITE_PATH = Path("data/audit.db")

DIALECT = {
    "sqlite": {"id": "INTEGER PRIMARY KEY AUTOINCREMENT", "float": "REAL"},
    "postgres": {"id": "BIGSERIAL PRIMARY KEY", "float": "DOUBLE PRECISION"},
}

try:  # psycopg is only needed when DATABASE_URL is set
    import psycopg
    from psycopg.rows import dict_row
    INTEGRITY_ERRORS: tuple[type[BaseException], ...] = (sqlite3.IntegrityError, psycopg.IntegrityError)
except ImportError:  # pragma: no cover
    psycopg = None  # type: ignore[assignment]
    INTEGRITY_ERRORS = (sqlite3.IntegrityError,)

_pg_connection: Any = None
_pg_lock = threading.Lock()
_schemas_ready: set[str] = set()
_schema_lock = threading.Lock()


def database_url() -> str | None:
    url = os.environ.get("DATABASE_URL", "").strip()
    return url or None


def is_postgres() -> bool:
    return database_url() is not None


def describe() -> str:
    """Where data is stored, for health checks (never shows the password)."""
    url = database_url()
    if not url:
        return f"SQLite file {SQLITE_PATH}"
    host = url.split("@")[-1].split("/")[0].split("?")[0]
    return f"Postgres at {host}"


def _pg_connect() -> Any:
    if psycopg is None:
        raise RuntimeError("DATABASE_URL is set but psycopg isn't installed.")
    try:
        return psycopg.connect(database_url(), row_factory=dict_row, autocommit=True, connect_timeout=15)
    except psycopg.Error as exc:
        # `from None` drops the original error, whose text can contain the password.
        raise DatabaseError(f"Couldn't connect to the database ({describe()}): {scrub(str(exc))}") from None


class DatabaseError(RuntimeError):
    """A database problem, with any password removed from the message."""


def scrub(text: str) -> str:
    """Remove database passwords from a message, whatever form the connection string is in."""
    url = database_url() or ""
    match = re.match(r"^[A-Za-z+]+://[^:/@\s]*:([^@\s]+)@", url)
    if match:
        text = text.replace(match.group(1), "***")
    text = re.sub(r"(postgres(?:ql)?://[^:/@\s]*:)[^@\s]+@", r"\1***@", text)
    text = re.sub(r"(password\s*=\s*)\S+", r"\1***", text, flags=re.IGNORECASE)
    text = re.sub(r'"[^"\s]*@', '"***@', text)  # fragments like "secret@host" in parser errors
    return text


class Database:
    """Use as a context manager:  with Database() as db: db.fetchall("SELECT ...")"""

    def __init__(self) -> None:
        self.postgres = is_postgres()
        self.kind = "postgres" if self.postgres else "sqlite"
        self._con: sqlite3.Connection | None = None
        if not self.postgres:
            SQLITE_PATH.parent.mkdir(parents=True, exist_ok=True)
            self._con = sqlite3.connect(SQLITE_PATH, timeout=30, isolation_level=None)  # save each write immediately
            self._con.row_factory = sqlite3.Row

    # ---- core --------------------------------------------------------------

    def _run(self, sql: str, params: tuple | list, fetch: Callable[[Any], Any]) -> Any:
        if not self.postgres:
            assert self._con is not None
            return fetch(self._con.execute(sql, params))

        global _pg_connection
        sql = sql.replace("?", "%s")
        with _pg_lock:
            for attempt in (1, 2):
                try:
                    if _pg_connection is None or _pg_connection.closed:
                        _pg_connection = _pg_connect()
                    return fetch(_pg_connection.execute(sql, params))
                except psycopg.OperationalError:  # connection dropped (e.g. Neon paused): reconnect once
                    _pg_connection = None
                    if attempt == 2:
                        raise
        return None  # not reached

    def fetchone(self, sql: str, params: tuple | list = ()) -> dict[str, Any] | None:
        return self._run(sql, params, lambda cur: (lambda row: dict(row) if row else None)(cur.fetchone()))

    def fetchall(self, sql: str, params: tuple | list = ()) -> list[dict[str, Any]]:
        return self._run(sql, params, lambda cur: [dict(row) for row in cur.fetchall()])

    def execute(self, sql: str, params: tuple | list = ()) -> int:
        """Run a statement; returns the number of rows affected."""
        return self._run(sql, params, lambda cur: cur.rowcount)

    def insert(self, sql: str, params: tuple | list = ()) -> int:
        """Run an INSERT into a table with an `id` column; returns the new id."""
        if self.postgres:
            return self._run(sql + " RETURNING id", params, lambda cur: cur.fetchone()["id"])
        return self._run(sql, params, lambda cur: cur.lastrowid)

    def ensure_schema(self, name: str, script: str) -> None:
        """Create tables once per process. `script` may use {id} and {float}."""
        key = f"{self.kind}:{name}"
        if key in _schemas_ready:
            return
        with _schema_lock:
            if key in _schemas_ready:
                return
            for statement in script.format(**DIALECT[self.kind]).split(";"):
                if statement.strip():
                    self.execute(statement)
            _schemas_ready.add(key)

    # ---- lifecycle ---------------------------------------------------------

    def close(self, commit: bool = True) -> None:
        if self._con is not None:
            if commit:
                self._con.commit()
            else:
                self._con.rollback()
            self._con.close()
            self._con = None

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, exc_type: object, *rest: object) -> None:
        self.close(commit=exc_type is None)
