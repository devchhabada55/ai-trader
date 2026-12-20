"""SQLite storage for sessions, market data, proposals, fills, and audit."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from trader.clock import now_ist
from trader.config import db_path as configured_db_path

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
    closed_at TEXT
);
"""


def db_path() -> Path:
    return configured_db_path()


def connect(path: Path | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(path or db_path(), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db(path: Path | None = None) -> None:
    with connect(path) as conn:
        conn.executescript(SCHEMA)
        conn.commit()


@contextmanager
def get_conn(path: Path | None = None) -> Iterator[sqlite3.Connection]:
    conn = connect(path)
    try:
        yield conn
        conn.commit()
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
