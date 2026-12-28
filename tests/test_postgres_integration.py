"""Real PostgreSQL integration tests against an isolated Supabase schema.

These tests are not mocks. They must never write to the public application schema.
"""

from __future__ import annotations

import hashlib
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from dotenv import dotenv_values

from trader.agents.pipeline import ResearchPipeline
from trader.config import ROOT
from trader.data.candles import CandleLoader
from trader.data.instruments import InstrumentStore
from trader.data.news import NewsIngestor
from trader.db import PG_MAX_CONNECTIONS, audit, connect, get_conn, init_db, kv_get, kv_set
from trader.paper.account import closed_trade_pnl, reconstruct_account
from trader.paper.journal import PaperJournal

IST = ZoneInfo("Asia/Kolkata")
TEST_SCHEMA = "ai_trader_compat_audit"
PUBLIC_TABLES = [
    "sessions",
    "instruments",
    "candles",
    "news_items",
    "event_cards",
    "research_reports",
    "proposals",
    "risk_decisions",
    "orders",
    "fills",
    "audit_log",
    "kv",
    "paper_trades",
    "paper_signals",
    "schema_meta",
]


def _sqlite_fingerprint() -> tuple[int, float, str] | None:
    path = Path(r"e:/Trading/data/trader.db")
    if not path.exists():
        return None
    data = path.read_bytes()
    return path.stat().st_size, path.stat().st_mtime, hashlib.sha256(data).hexdigest()


def _public_counts(conn: Any) -> dict[str, int]:
    counts: dict[str, int] = {}
    for table in PUBLIC_TABLES:
        counts[table] = int(conn.execute(f"SELECT COUNT(*) AS n FROM public.{table}").fetchone()["n"])
    return counts


@pytest.fixture()
def postgres_isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    values = dotenv_values(ROOT / ".env")
    url = (values.get("DATABASE_URL") or "").strip()
    if not url:
        pytest.skip("DATABASE_URL is not configured for isolated PostgreSQL integration tests")
    sqlite_before = _sqlite_fingerprint()
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("DATABASE_SSL_MODE", "require")
    monkeypatch.setenv("DATABASE_BACKEND", "postgres")
    monkeypatch.delenv("DATABASE_SCHEMA", raising=False)
    monkeypatch.setenv("TRADER_DB_PATH", str(tmp_path / "ledger.db"))
    monkeypatch.setenv("PAPER_SESSION_ENABLED", "false")

    admin = connect()
    try:
        public_before = _public_counts(admin)
        admin.execute(f"CREATE SCHEMA IF NOT EXISTS {TEST_SCHEMA}")
        admin.commit()
    finally:
        admin.close()

    monkeypatch.setenv("DATABASE_SCHEMA", TEST_SCHEMA)
    init_db()
    try:
        yield tmp_path / "ledger.db"
    finally:
        monkeypatch.delenv("DATABASE_SCHEMA", raising=False)
        cleaner = connect()
        try:
            public_after = _public_counts(cleaner)
            cleaner.execute(f"DROP SCHEMA IF EXISTS {TEST_SCHEMA} CASCADE")
            cleaner.commit()
        finally:
            cleaner.close()
        assert public_after == public_before
        assert _sqlite_fingerprint() == sqlite_before


def _instrument(**overrides):
    row = {
        "instrument_token": 201,
        "exchange": "NFO",
        "tradingsymbol": "PGTESTNIFTY26D2925750CE",
        "name": "NIFTY",
        "instrument_type": "CE",
        "segment": "NFO-OPT",
        "lot_size": 65,
        "tick_size": 0.05,
        "expiry": "2026-12-29",
        "strike": 25750,
    }
    row.update(overrides)
    return row


def test_postgres_instrument_insert_update_read_and_composite_key(postgres_isolated: Path) -> None:
    store = InstrumentStore(postgres_isolated)
    day = datetime(2026, 12, 21, tzinfo=IST).date()
    store.replace_all([_instrument()], validate_expiry_against=day)
    first = store.get("NFO", "PGTESTNIFTY26D2925750CE")
    assert first is not None
    assert int(first["lot_size"]) == 65
    store.replace_all(
        [
            _instrument(lot_size=75),
            _instrument(
                exchange="NSE",
                tradingsymbol="PGTESTNIFTY26D2925750CE",
                instrument_token=202,
                instrument_type="EQ",
                lot_size=1,
                expiry="",
                strike=None,
                name="NIFTY",
            ),
        ],
        validate_expiry_against=day,
    )
    updated = store.get("NFO", "PGTESTNIFTY26D2925750CE")
    other = store.get("NSE", "PGTESTNIFTY26D2925750CE")
    assert updated is not None and int(updated["lot_size"]) == 75
    assert other is not None and other["exchange"] == "NSE"


def test_postgres_candles_insert_order_and_duplicate_timestamp(postgres_isolated: Path) -> None:
    loader = CandleLoader(postgres_isolated)
    loader.store(
        "NSE:NIFTY 50",
        "5minute",
        [
            {"date": "2026-12-21T09:20:00+05:30", "open": 2, "high": 2, "low": 2, "close": 2, "volume": 2},
            {"date": "2026-12-21T09:15:00+05:30", "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1},
        ],
    )
    loader.store(
        "NSE:NIFTY 50",
        "5minute",
        [{"date": "2026-12-21T09:15:00+05:30", "open": 9, "high": 9, "low": 9, "close": 9, "volume": 9}],
    )
    rows = loader.load_range(
        "NSE:NIFTY 50",
        "5minute",
        datetime(2026, 12, 21, 9, 15, tzinfo=IST),
        datetime(2026, 12, 21, 9, 20, tzinfo=IST),
    )
    assert [row["ts"] for row in rows] == ["2026-12-21T09:15:00+05:30", "2026-12-21T09:20:00+05:30"]
    assert float(rows[0]["close"]) == 9


def test_postgres_news_duplicate_hash_does_not_abort(postgres_isolated: Path) -> None:
    news = NewsIngestor(postgres_isolated)
    stored = news.ingest_entries(
        "pg-compat",
        [
            {"title": "PG compat news", "link": "https://example.invalid/pg-a", "summary": "one"},
            {"title": "PG compat news", "link": "https://example.invalid/pg-a", "summary": "one"},
            {"title": "PG compat news 2", "link": "https://example.invalid/pg-b", "summary": "two"},
        ],
    )
    assert stored == 2
    assert len(news.recent()) == 2


def test_postgres_research_report_insert_and_update(postgres_isolated: Path) -> None:
    research = ResearchPipeline(postgres_isolated)
    research.update_report(
        {
            "report_id": "pg-report-1",
            "trade_date": "2026-12-21",
            "created_at": "2026-12-21T09:00:00+05:30",
            "notes": "first",
        }
    )
    research.update_report(
        {
            "report_id": "pg-report-1",
            "trade_date": "2026-12-21",
            "created_at": "2026-12-21T10:00:00+05:30",
            "notes": "second",
        }
    )
    loaded = research.report_on("2026-12-21")
    assert loaded is not None
    assert loaded["notes"] == "second"
    assert loaded["created_at"] == "2026-12-21T10:00:00+05:30"


def test_postgres_journal_signals_kv_audit(postgres_isolated: Path) -> None:
    journal = PaperJournal(postgres_isolated)
    journal.open_trade(
        {
            "trade_id": "pg-trade-1",
            "trade_date": "2026-12-21",
            "instrument": "NFO:PGTESTNIFTY26D2925750CE",
            "side": "BUY",
            "setup": "momentum_chase",
            "quantity": 65,
            "entry": 100,
            "stop_loss": 95,
            "target": 110,
            "opened_at": "2026-12-21T10:00:00+05:30",
            "research": {"thesis": "postgres"},
        }
    )
    journal.open_trade(
        {
            "trade_id": "pg-trade-2",
            "trade_date": "2026-12-21",
            "instrument": "NFO:PGTESTNIFTY26D2925800CE",
            "side": "BUY",
            "setup": "momentum_chase",
            "quantity": 65,
            "entry": 90,
            "stop_loss": 85,
            "target": 100,
            "opened_at": "2026-12-21T10:05:00+05:30",
            "research": {"thesis": "postgres-2"},
        }
    )
    expected_pnl, _charges = closed_trade_pnl(
        {
            "instrument": "NFO:PGTESTNIFTY26D2925750CE",
            "side": "BUY",
            "quantity": 65,
            "entry": 100,
            "exit_price": 110,
        }
    )
    journal.close_trade("pg-trade-1", 110, expected_pnl, "target", flags="compat")
    rows = journal.all_trades()
    assert [row["trade_id"] for row in rows] == ["pg-trade-1", "pg-trade-2"]
    closed = journal.open_trades()
    assert len(closed) == 1
    assert rows[0]["status"] == "closed"
    assert rows[0]["flags"] == "compat"
    journal.record_signal(
        {
            "trade_date": "2026-12-21",
            "instrument": "NFO:PGTESTNIFTY26D2925750CE",
            "underlying": "NIFTY",
            "strategy": "momentum_chase",
            "direction": "CE",
            "signal_bar_ts": "2026-12-21T10:00:00+05:30",
            "status": "entered",
        }
    )
    signals = journal.signals_on("2026-12-21")
    assert signals[0]["status"] == "entered"
    assert journal.has_signal_attempt(
        "2026-12-21", "NIFTY", "momentum_chase", "CE", "2026-12-21T10:00:00+05:30"
    )
    kv_set("pg_compat_key", {"ok": True}, postgres_isolated)
    kv_set("pg_compat_key", {"ok": False}, postgres_isolated)
    assert kv_get("pg_compat_key", path=postgres_isolated) == {"ok": False}
    audit("pg_compat_audit", {"n": 1}, postgres_isolated)
    with get_conn(postgres_isolated) as conn:
        events = conn.execute("SELECT kind, created_at FROM audit_log ORDER BY id").fetchall()
    assert events[-1]["kind"] == "pg_compat_audit"
    assert events[-1]["created_at"]


def test_postgres_account_reconstruction_from_journal(postgres_isolated: Path) -> None:
    journal = PaperJournal(postgres_isolated)
    journal.open_trade(
        {
            "trade_id": "pg-recon-1",
            "trade_date": "2026-12-21",
            "instrument": "NFO:PGTESTNIFTY26D2925750CE",
            "side": "BUY",
            "setup": "momentum_chase",
            "quantity": 65,
            "entry": 100,
            "stop_loss": 95,
            "target": 110,
            "opened_at": "2026-12-21T10:00:00+05:30",
        }
    )
    expected_pnl, _charges = closed_trade_pnl(
        {
            "instrument": "NFO:PGTESTNIFTY26D2925750CE",
            "side": "BUY",
            "quantity": 65,
            "entry": 100,
            "exit_price": 110,
        }
    )
    journal.close_trade("pg-recon-1", 110, expected_pnl, "target")
    book = reconstruct_account(100000, journal.all_trades())
    assert book["ok"] is True
    assert book["realized_pnl"] == expected_pnl
    assert book["cash"] != 100000

    incomplete = reconstruct_account(
        100000,
        [
            {
                "trade_id": "pg-bad-1",
                "instrument": "NFO:PGTESTNIFTY26D2925750CE",
                "quantity": 65,
                "entry": 100,
                "status": "closed",
                "side": "BUY",
                "opened_at": "2026-12-21T10:00:00+05:30",
            }
        ],
    )
    assert incomplete["ok"] is False
    assert incomplete["discrepancies"]

    empty = reconstruct_account(100000, [])
    assert empty["ok"] is False
    assert empty["established"] is False
    initialized_empty = reconstruct_account(100000, [], initialized=True, expected_trade_count=0)
    assert initialized_empty["ok"] is True
    assert initialized_empty["cash"] == 100000


def test_postgres_journal_survives_reconnect_and_history_from_db(postgres_isolated: Path) -> None:
    journal = PaperJournal(postgres_isolated)
    journal.open_trade(
        {
            "trade_id": "pg-persist-1",
            "trade_date": "2026-12-21",
            "instrument": "NFO:PGTESTNIFTY26D2925750CE",
            "side": "BUY",
            "setup": "momentum_chase",
            "quantity": 65,
            "entry": 100,
            "stop_loss": 95,
            "target": 110,
            "opened_at": "2026-12-21T10:00:00+05:30",
            "research": {"thesis": "persist"},
        }
    )
    expected_pnl, _charges = closed_trade_pnl(
        {
            "instrument": "NFO:PGTESTNIFTY26D2925750CE",
            "side": "BUY",
            "quantity": 65,
            "entry": 100,
            "exit_price": 110,
        }
    )
    journal.close_trade("pg-persist-1", 110, expected_pnl, "target")
    journal.save_day_analysis("2026-12-21", {"notes": "postgres-history"})
    reconnected = PaperJournal(postgres_isolated)
    rows = reconnected.all_trades()
    assert len(rows) == 1
    assert rows[0]["trade_id"] == "pg-persist-1"
    assert rows[0]["status"] == "closed"
    book = reconstruct_account(100000, rows, initialized=True, expected_trade_count=1)
    assert book["ok"] is True
    assert book["realized_pnl"] == expected_pnl
    history = reconnected.history()
    assert history["days"]["2026-12-21"]["trades"][0]["trade_id"] == "pg-persist-1"
    assert history["days"]["2026-12-21"]["analysis"]["notes"] == "postgres-history"


def test_postgres_commit_rollback_and_close(postgres_isolated: Path) -> None:
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO kv(key, value) VALUES(?, ?)",
            ("pg_commit_key", '"committed"'),
        )
    with get_conn() as conn:
        row = conn.execute("SELECT value FROM kv WHERE key=?", ("pg_commit_key",)).fetchone()
    assert row is not None

    conn = connect()
    try:
        conn.execute(
            "INSERT INTO kv(key, value) VALUES(?, ?)",
            ("pg_rollback_key", '"rolled"'),
        )
        conn.rollback()
    finally:
        conn.close()
        assert conn._closed is True
    with get_conn() as conn:
        missing = conn.execute("SELECT value FROM kv WHERE key=?", ("pg_rollback_key",)).fetchone()
    assert missing is None

    failed = connect()
    try:
        with pytest.raises(Exception):
            failed.execute("INSERT INTO missing_table(id) VALUES (1)")
        failed.rollback()
    finally:
        failed.close()
        assert failed._closed is True


def test_postgres_connection_cap_is_respected(postgres_isolated: Path) -> None:
    held: list[Any] = []
    acquired: dict[str, Any] = {"conn": None}
    worker: threading.Thread | None = None
    try:
        held = [connect() for _ in range(PG_MAX_CONNECTIONS)]

        def _fifth() -> None:
            acquired["conn"] = connect()

        worker = threading.Thread(target=_fifth)
        worker.start()
        time.sleep(0.4)
        assert acquired["conn"] is None
        held[0].close()
        worker.join(timeout=20)
        assert acquired["conn"] is not None
    finally:
        if acquired["conn"] is not None:
            acquired["conn"].close()
        for conn in held:
            conn.close()
        if worker is not None:
            worker.join(timeout=5)
