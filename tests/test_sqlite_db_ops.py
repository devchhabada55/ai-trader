"""SQLite regression coverage for application database operations."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from trader.agents.pipeline import ResearchPipeline
from trader.data.candles import CandleLoader
from trader.data.instruments import InstrumentStore
from trader.data.news import NewsIngestor
from trader.db import audit, get_conn, kv_get, kv_set
from trader.paper.account import closed_trade_pnl, reconstruct_account
from trader.paper.journal import PaperJournal

IST = ZoneInfo("Asia/Kolkata")


def _instrument(**overrides):
    row = {
        "instrument_token": 101,
        "exchange": "NFO",
        "tradingsymbol": "NIFTY26D2925750CE",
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


def test_sqlite_instrument_insert_update_read_and_composite_key(tmp_db: Path) -> None:
    store = InstrumentStore(tmp_db)
    store.replace_all([_instrument()], validate_expiry_against=datetime(2026, 12, 21, tzinfo=IST).date())
    first = store.get("NFO", "NIFTY26D2925750CE")
    assert first is not None
    assert first["lot_size"] == 65
    store.replace_all(
        [_instrument(lot_size=75), _instrument(exchange="NSE", tradingsymbol="NIFTY26D2925750CE", instrument_type="EQ", lot_size=1, expiry=None, strike=None)],
        validate_expiry_against=datetime(2026, 12, 21, tzinfo=IST).date(),
    )
    updated = store.get("NFO", "NIFTY26D2925750CE")
    other = store.get("NSE", "NIFTY26D2925750CE")
    assert updated is not None and updated["lot_size"] == 75
    assert other is not None and other["exchange"] == "NSE"


def test_sqlite_candles_insert_order_and_duplicate_timestamp(tmp_db: Path) -> None:
    loader = CandleLoader(tmp_db)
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
    assert rows[0]["close"] == 9


def test_sqlite_news_duplicate_hash_does_not_abort(tmp_db: Path) -> None:
    news = NewsIngestor(tmp_db)
    entries = [
        {"title": "Compat news", "link": "https://example.invalid/a", "summary": "one"},
        {"title": "Compat news", "link": "https://example.invalid/a", "summary": "one"},
        {"title": "Compat news 2", "link": "https://example.invalid/b", "summary": "two"},
    ]
    stored = news.ingest_entries("compat", entries)
    assert stored == 2
    assert len(news.recent()) == 2


def test_sqlite_research_report_insert_and_update(tmp_db: Path) -> None:
    research = ResearchPipeline(tmp_db)
    research.update_report(
        {
            "report_id": "sqlite-report-1",
            "trade_date": "2026-12-21",
            "created_at": "2026-12-21T09:00:00+05:30",
            "notes": "first",
        }
    )
    research.update_report(
        {
            "report_id": "sqlite-report-1",
            "trade_date": "2026-12-21",
            "created_at": "2026-12-21T10:00:00+05:30",
            "notes": "second",
        }
    )
    loaded = research.report_on("2026-12-21")
    assert loaded is not None
    assert loaded["notes"] == "second"


def test_sqlite_journal_signals_kv_audit_and_reconstruction(tmp_db: Path) -> None:
    journal = PaperJournal(tmp_db)
    journal.open_trade(
        {
            "trade_id": "sqlite-trade-1",
            "trade_date": "2026-12-21",
            "instrument": "NFO:NIFTY26D2925750CE",
            "side": "BUY",
            "setup": "momentum_chase",
            "quantity": 65,
            "entry": 100,
            "stop_loss": 95,
            "target": 110,
            "opened_at": "2026-12-21T10:00:00+05:30",
            "research": {"thesis": "sqlite"},
        }
    )
    expected_pnl, _charges = closed_trade_pnl(
        {
            "instrument": "NFO:NIFTY26D2925750CE",
            "side": "BUY",
            "quantity": 65,
            "entry": 100,
            "exit_price": 110,
        }
    )
    journal.close_trade("sqlite-trade-1", 110, expected_pnl, "target", flags="compat")
    rows = journal.all_trades()
    assert rows[0]["status"] == "closed"
    assert rows[0]["flags"] == "compat"
    journal.record_signal(
        {
            "trade_date": "2026-12-21",
            "instrument": "NFO:NIFTY26D2925750CE",
            "underlying": "NIFTY",
            "strategy": "momentum_chase",
            "direction": "CE",
            "signal_bar_ts": "2026-12-21T10:00:00+05:30",
            "status": "entered",
        }
    )
    assert journal.has_signal_attempt(
        "2026-12-21", "NIFTY", "momentum_chase", "CE", "2026-12-21T10:00:00+05:30"
    )
    kv_set("compat_key", {"ok": True}, tmp_db)
    kv_set("compat_key", {"ok": False}, tmp_db)
    assert kv_get("compat_key", path=tmp_db) == {"ok": False}
    audit("compat_audit", {"n": 1}, tmp_db)
    with get_conn(tmp_db) as conn:
        kinds = [row["kind"] for row in conn.execute("SELECT kind FROM audit_log ORDER BY id").fetchall()]
    assert "compat_audit" in kinds
    book = reconstruct_account(100000, journal.all_trades())
    assert book["ok"] is True
    assert book["realized_pnl"] == expected_pnl
