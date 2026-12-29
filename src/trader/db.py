"""Shared storage API for SQLite and optional PostgreSQL backends."""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlparse

from trader.clock import now_ist
from trader.config import database_backend, database_schema, database_ssl_mode, database_url
from trader.config import db_path as configured_db_path

SCHEMA_VERSION = 1
PG_MAX_CONNECTIONS = 4
PG_SLOT_WAIT_SECONDS = 30
PG_CONNECT_TIMEOUT_SECONDS = 15

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    user_id TEXT,
    access_token_enc TEXT NOT NULL,
    login_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS instruments (
    instrument_token INTEGER,
    exchange TEXT NOT NULL,
    tradingsymbol TEXT NOT NULL,
    name TEXT,
    instrument_type TEXT,
    segment TEXT,
    lot_size INTEGER,
    tick_size REAL,
    expiry TEXT,
    strike REAL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (exchange, tradingsymbol)
);

CREATE TABLE IF NOT EXISTS candles (
    instrument TEXT NOT NULL,
    interval TEXT NOT NULL,
    ts TEXT NOT NULL,
    open REAL NOT NULL,
    high REAL NOT NULL,
    low REAL NOT NULL,
    close REAL NOT NULL,
    volume REAL NOT NULL,
    PRIMARY KEY (instrument, interval, ts)
);

CREATE TABLE IF NOT EXISTS news_items (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT,
    published_at TEXT,
    body TEXT,
    content_hash TEXT NOT NULL UNIQUE,
    ingested_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS event_cards (
    id TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS research_reports (
    id TEXT PRIMARY KEY,
    trade_date TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS proposals (
    proposal_id TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS risk_decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    proposal_id TEXT NOT NULL,
    decision TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    order_id TEXT PRIMARY KEY,
    proposal_id TEXT,
    payload TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fills (
    fill_id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS paper_trades (
    trade_id TEXT PRIMARY KEY,
    trade_date TEXT NOT NULL,
    instrument TEXT NOT NULL,
    side TEXT NOT NULL,
    setup TEXT NOT NULL,
    quantity INTEGER NOT NULL,
    entry REAL NOT NULL,
    stop_loss REAL NOT NULL,
    target REAL NOT NULL,
    exit_price REAL,
    pnl REAL,
    status TEXT NOT NULL,
    exit_reason TEXT,
    research_json TEXT,
    opened_at TEXT NOT NULL,
    closed_at TEXT,
    flags TEXT
);

CREATE TABLE IF NOT EXISTS paper_signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_date TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    instrument TEXT NOT NULL,
    expiry TEXT,
    underlying TEXT,
    strategy TEXT,
    direction TEXT,
    signal_bar_ts TEXT,
    bid REAL,
    ask REAL,
    spread_pct REAL,
    regime TEXT,
    status TEXT NOT NULL,
    reason TEXT
);
"""

PG_SCHEMA_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS schema_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sessions (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        user_id TEXT,
        access_token_enc TEXT NOT NULL,
        login_at TEXT NOT NULL,
        expires_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS instruments (
        instrument_token INTEGER,
        exchange TEXT NOT NULL,
        tradingsymbol TEXT NOT NULL,
        name TEXT,
        instrument_type TEXT,
        segment TEXT,
        lot_size INTEGER,
        tick_size DOUBLE PRECISION,
        expiry TEXT,
        strike DOUBLE PRECISION,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (exchange, tradingsymbol)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS candles (
        instrument TEXT NOT NULL,
        interval TEXT NOT NULL,
        ts TEXT NOT NULL,
        open DOUBLE PRECISION NOT NULL,
        high DOUBLE PRECISION NOT NULL,
        low DOUBLE PRECISION NOT NULL,
        close DOUBLE PRECISION NOT NULL,
        volume DOUBLE PRECISION NOT NULL,
        PRIMARY KEY (instrument, interval, ts)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS news_items (
        id TEXT PRIMARY KEY,
        source TEXT NOT NULL,
        title TEXT NOT NULL,
        url TEXT,
        published_at TEXT,
        body TEXT,
        content_hash TEXT NOT NULL UNIQUE,
        ingested_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS event_cards (
        id TEXT PRIMARY KEY,
        payload TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS research_reports (
        id TEXT PRIMARY KEY,
        trade_date TEXT NOT NULL,
        payload TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS proposals (
        proposal_id TEXT PRIMARY KEY,
        payload TEXT NOT NULL,
        status TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS risk_decisions (
        id INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        proposal_id TEXT NOT NULL,
        decision TEXT NOT NULL,
        payload TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS orders (
        order_id TEXT PRIMARY KEY,
        proposal_id TEXT,
        payload TEXT NOT NULL,
        status TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fills (
        fill_id TEXT PRIMARY KEY,
        order_id TEXT NOT NULL,
        payload TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS audit_log (
        id INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        kind TEXT NOT NULL,
        payload TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS kv (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS paper_trades (
        trade_id TEXT PRIMARY KEY,
        trade_date TEXT NOT NULL,
        instrument TEXT NOT NULL,
        side TEXT NOT NULL,
        setup TEXT NOT NULL,
        quantity INTEGER NOT NULL,
        entry DOUBLE PRECISION NOT NULL,
        stop_loss DOUBLE PRECISION NOT NULL,
        target DOUBLE PRECISION NOT NULL,
        exit_price DOUBLE PRECISION,
        pnl DOUBLE PRECISION,
        status TEXT NOT NULL,
        exit_reason TEXT,
        research_json TEXT,
        opened_at TEXT NOT NULL,
        closed_at TEXT,
        flags TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS paper_signals (
        id INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        trade_date TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        instrument TEXT NOT NULL,
        expiry TEXT,
        underlying TEXT,
        strategy TEXT,
        direction TEXT,
        signal_bar_ts TEXT,
        bid DOUBLE PRECISION,
        ask DOUBLE PRECISION,
        spread_pct DOUBLE PRECISION,
        regime TEXT,
        status TEXT NOT NULL,
        reason TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_paper_trades_trade_date ON paper_trades (trade_date)",
    "CREATE INDEX IF NOT EXISTS idx_paper_trades_status ON paper_trades (status)",
    "CREATE INDEX IF NOT EXISTS idx_paper_signals_trade_date ON paper_signals (trade_date)",
    """
    CREATE INDEX IF NOT EXISTS idx_paper_signals_attempt
    ON paper_signals (trade_date, underlying, strategy, direction, signal_bar_ts, status)
    """,
    "CREATE INDEX IF NOT EXISTS idx_research_reports_trade_date ON research_reports (trade_date, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_audit_log_kind_created ON audit_log (kind, created_at)",
]

_pg_slots = threading.BoundedSemaphore(PG_MAX_CONNECTIONS)


def db_path() -> Path:
    return configured_db_path()


def adapt_sql(sql: str) -> str:
    """Convert SQLite qmark placeholders to psycopg format without touching literals."""
    out: list[str] = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        if ch == "-" and nxt == "-":
            end = sql.find("\n", i)
            fragment = sql[i:] if end < 0 else sql[i : end + 1]
            out.append(fragment.replace("%", "%%"))
            if end < 0:
                break
            i = end + 1
            continue
        if ch == "/" and nxt == "*":
            end = sql.find("*/", i + 2)
            fragment = sql[i:] if end < 0 else sql[i : end + 2]
            out.append(fragment.replace("%", "%%"))
            if end < 0:
                break
            i = end + 2
            continue
        if ch in {"'", '"'}:
            quote = ch
            out.append(ch)
            i += 1
            while i < n:
                current = sql[i]
                if current == "%":
                    out.append("%%")
                    i += 1
                    continue
                out.append(current)
                if current == quote:
                    if i + 1 < n and sql[i + 1] == quote:
                        out.append(sql[i + 1])
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        if ch == "%":
            out.append("%%")
            i += 1
            continue
        if ch == "?":
            out.append("%s")
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


class CompatRow(dict):
    """Dict row that also supports sqlite-style positional access."""

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, int):
            return list(self.values())[key]
        return super().__getitem__(key)


class PostgresCursor:
    def __init__(self, cursor: Any) -> None:
        self._cursor = cursor

    @property
    def rowcount(self) -> int:
        return int(getattr(self._cursor, "rowcount", -1))

    def fetchone(self) -> CompatRow | None:
        row = self._cursor.fetchone()
        if row is None:
            return None
        return CompatRow(row)

    def fetchall(self) -> list[CompatRow]:
        return [CompatRow(row) for row in self._cursor.fetchall()]


class PostgresConnection:
    def __init__(self, raw: Any, release: Any | None = None) -> None:
        self._raw = raw
        self._release = release
        self._closed = False

    def execute(self, sql: str, params: Any = None) -> PostgresCursor:
        cursor = self._raw.cursor()
        adapted = adapt_sql(sql)
        if params is None:
            cursor.execute(adapted)
        else:
            cursor.execute(adapted, params)
        return PostgresCursor(cursor)

    def executemany(self, sql: str, params_seq: Any) -> PostgresCursor:
        cursor = self._raw.cursor()
        cursor.executemany(adapt_sql(sql), params_seq)
        return PostgresCursor(cursor)

    def commit(self) -> None:
        self._raw.commit()

    def rollback(self) -> None:
        self._raw.rollback()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._raw.close()
        finally:
            if self._release is not None:
                self._release()
                self._release = None

    def __enter__(self) -> PostgresConnection:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        try:
            if exc_type is None:
                self.commit()
            else:
                self.rollback()
        finally:
            self.close()
        return False


def _direct_supabase_ipv6_only(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if not (host.startswith("db.") and host.endswith(".supabase.co")):
        return False
    try:
        infos = socket.getaddrinfo(host, parsed.port or 5432, type=socket.SOCK_STREAM)
    except OSError:
        return False
    families = {item[0] for item in infos}
    return socket.AF_INET6 in families and socket.AF_INET not in families


def _postgres_failure_message(url: str, exc: Exception | None = None) -> str:
    if _direct_supabase_ipv6_only(url):
        return (
            "PostgreSQL connection failed: Render cannot reach the direct Supabase IPv6 host; "
            "set DATABASE_URL to the Session pooler URI"
        )
    text = str(exc or "").lower()
    if "password authentication failed" in text or "authentication failed" in text:
        return "PostgreSQL connection failed: authentication failed"
    if "timeout" in text or "timed out" in text:
        return "PostgreSQL connection failed: timed out"
    if "network is unreachable" in text or "enetunreach" in text:
        return "PostgreSQL connection failed: network unreachable"
    return "PostgreSQL connection failed"


def _psycopg_connect(url: str, sslmode: str) -> Any:
    try:
        import psycopg
        from psycopg.rows import dict_row
    except ImportError as exc:
        raise RuntimeError("psycopg is required when DATABASE_BACKEND=postgres") from exc
    return psycopg.connect(
        url,
        sslmode=sslmode,
        row_factory=dict_row,
        connect_timeout=PG_CONNECT_TIMEOUT_SECONDS,
    )


def _connect_sqlite(path: Path | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(path or db_path(), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _connect_postgres() -> PostgresConnection:
    url = database_url()
    sslmode = database_ssl_mode()
    if os.getenv("RENDER") and _direct_supabase_ipv6_only(url):
        raise RuntimeError(_postgres_failure_message(url))
    if not _pg_slots.acquire(timeout=PG_SLOT_WAIT_SECONDS):
        raise RuntimeError("PostgreSQL connection limit reached")
    try:
        raw = _psycopg_connect(url, sslmode)
    except Exception as exc:
        _pg_slots.release()
        raise RuntimeError(_postgres_failure_message(url, exc)) from None
    conn = PostgresConnection(raw, release=_pg_slots.release)
    schema = database_schema()
    try:
        if schema:
            conn.execute(f"SET search_path TO {schema}, public")
        return conn
    except Exception:
        conn.close()
        raise


def connect(path: Path | None = None) -> Any:
    backend = database_backend()
    if backend == "postgres":
        return _connect_postgres()
    return _connect_sqlite(path)


def _init_sqlite(path: Path | None = None) -> None:
    with connect(path) as conn:
        conn.executescript(SCHEMA)
        cols = {row[1] for row in conn.execute("PRAGMA table_info(paper_trades)")}
        if "flags" not in cols:
            conn.execute("ALTER TABLE paper_trades ADD COLUMN flags TEXT")
        conn.commit()


def _init_postgres() -> None:
    conn = connect()
    try:
        for statement in PG_SCHEMA_STATEMENTS:
            conn.execute(statement)
        conn.execute("ALTER TABLE paper_trades ADD COLUMN IF NOT EXISTS flags TEXT")
        row = conn.execute(
            "SELECT value FROM schema_meta WHERE key=?",
            ("schema_version",),
        ).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO schema_meta(key, value) VALUES(?, ?)",
                ("schema_version", str(SCHEMA_VERSION)),
            )
        else:
            current = int(row["value"])
            if current > SCHEMA_VERSION:
                raise RuntimeError("PostgreSQL schema version is newer than this application")
            if current < SCHEMA_VERSION:
                conn.execute(
                    "UPDATE schema_meta SET value=? WHERE key=?",
                    (str(SCHEMA_VERSION), "schema_version"),
                )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(path: Path | None = None) -> None:
    if database_backend() == "postgres":
        _init_postgres()
        return
    _init_sqlite(path)


@contextmanager
def get_conn(path: Path | None = None) -> Iterator[Any]:
    conn = connect(path)
    try:
        yield conn
        conn.commit()
    except Exception:
        if database_backend() == "postgres":
            conn.rollback()
        raise
    finally:
        conn.close()


def audit(kind: str, payload: dict[str, Any], path: Path | None = None) -> None:
    with get_conn(path) as conn:
        conn.execute(
            "INSERT INTO audit_log (kind, payload, created_at) VALUES (?, ?, ?)",
            (kind, json.dumps(payload, default=str), now_ist().isoformat()),
        )


def kv_set(key: str, value: Any, path: Path | None = None) -> None:
    with get_conn(path) as conn:
        conn.execute(
            "INSERT INTO kv(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(value, default=str)),
        )


def kv_get(key: str, default: Any = None, path: Path | None = None) -> Any:
    with get_conn(path) as conn:
        row = conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    if not row:
        return default
    return json.loads(row["value"])


def iso(dt: datetime | None = None) -> str:
    return now_ist(dt).isoformat()
