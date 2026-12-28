"""Account recovery safety: first-run init, missing history, restart, entry blocks."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from trader.db import get_conn, init_db
from trader.paper.ledger import ledger_dir
from trader.execution.paper import PaperBroker
from trader.paper.account import initialize_paper_account, reconstruct_account, recover_paper_account
from trader.paper.journal import PaperJournal
from trader.paper.session import PaperSession
from tests.fakes import book, seed_common_paper_contracts

IST = ZoneInfo("Asia/Kolkata")
SYMBOL = "NFO:NIFTY26D2225750CE"


def _wipe_ledger(db: Path) -> None:
    root = ledger_dir(db)
    for path in root.rglob("*"):
        if path.is_file():
            path.unlink()


def _open_row(trade_id: str = "rec-1") -> dict:
    return {
        "trade_id": trade_id,
        "trade_date": "2026-12-21",
        "instrument": SYMBOL,
        "side": "BUY",
        "setup": "opening_range_breakout",
        "quantity": 65,
        "entry": 100.0,
        "stop_loss": 95.0,
        "target": 110.0,
        "opened_at": "2026-12-21T10:00:00+05:30",
        "research": {"thesis": "recovery"},
    }


def test_uninitialized_empty_journal_is_not_a_fresh_account(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "fresh.db"
    monkeypatch.setenv("TRADER_DB_PATH", str(db))
    init_db(db)
    book = recover_paper_account(100000, [], db)
    assert book["ok"] is False
    assert book["established"] is False
    assert book["cash"] is None
    session = PaperSession(paper=PaperBroker(100_000), journal=PaperJournal(db))
    assert session._reconcile_ok is False
    assert session.snapshot()["cash"] is None


def test_explicit_first_run_initialization(tmp_db: Path) -> None:
    marker = initialize_paper_account(100000, tmp_db)
    assert marker["initialized"] is True
    book = recover_paper_account(100000, [], tmp_db)
    assert book["ok"] is True
    assert book["established"] is True
    assert book["cash"] == 100000
    session = PaperSession(paper=PaperBroker(100_000), journal=PaperJournal(tmp_db))
    assert session._reconcile_ok is True
    assert session.paper.cash == pytest.approx(100000)


def test_missing_journal_does_not_reset_to_starting_capital(tmp_db: Path) -> None:
    journal = PaperJournal(tmp_db)
    journal.open_trade(_open_row())
    journal.close_trade("rec-1", 110.0, 600.0, "target")
    with get_conn(tmp_db) as conn:
        conn.execute("DELETE FROM paper_trades")
    _wipe_ledger(tmp_db)
    book = recover_paper_account(100000, [], tmp_db)
    assert book["ok"] is False
    assert book["established"] is False
    assert book["cash"] is None
    session = PaperSession(paper=PaperBroker(100_000), journal=PaperJournal(tmp_db))
    assert session._reconcile_ok is False
    assert session.snapshot()["cash"] is None
    with pytest.raises(RuntimeError, match="journal history is missing"):
        initialize_paper_account(100000, tmp_db)


def test_incomplete_trade_history_is_not_ok() -> None:
    book = reconstruct_account(
        100000,
        [
            {
                "trade_id": "bad-1",
                "instrument": SYMBOL,
                "quantity": 65,
                "entry": 100,
                "status": "closed",
                "side": "BUY",
                "opened_at": "2026-12-21T10:00:00+05:30",
            }
        ],
        initialized=True,
    )
    assert book["ok"] is False
    assert book["discrepancies"]


def test_restart_after_open_position(tmp_db: Path) -> None:
    journal = PaperJournal(tmp_db)
    journal.open_trade(_open_row("open-1"))
    restored = PaperSession(paper=PaperBroker(100_000), journal=PaperJournal(tmp_db))
    assert restored._reconcile_ok is True
    assert len(restored.paper.positions()) == 1
    assert restored.paper.positions()[0].instrument == SYMBOL
    assert restored.paper.cash == pytest.approx(100000 - 6500)


def test_restart_after_closed_trade(tmp_db: Path) -> None:
    journal = PaperJournal(tmp_db)
    row = _open_row("closed-1")
    journal.open_trade(row)
    from trader.paper.account import closed_trade_pnl

    pnl, _ = closed_trade_pnl({**row, "exit_price": 110.0})
    journal.close_trade("closed-1", 110.0, pnl, "target")
    restored = PaperSession(paper=PaperBroker(100_000), journal=PaperJournal(tmp_db))
    assert restored._reconcile_ok is True
    assert restored.paper.positions() == []
    assert restored.paper.realized_pnl == pytest.approx(pnl)
    assert restored.paper.cash == pytest.approx(100000 + pnl)


def test_recovery_failure_blocks_new_entries(tmp_db: Path) -> None:
    journal = PaperJournal(tmp_db)
    journal.open_trade(_open_row("gone-1"))
    with get_conn(tmp_db) as conn:
        conn.execute("DELETE FROM paper_trades")
    _wipe_ledger(tmp_db)
    session = PaperSession(paper=PaperBroker(100_000), journal=PaperJournal(tmp_db))
    seed_common_paper_contracts(session.instruments)
    now = datetime(2026, 12, 21, 10, 0, tzinfo=IST)
    bars = []
    snap = session.step(
        now=now,
        bars_by_symbol={SYMBOL: bars, "NSE:NIFTY 50": bars},
        prices={SYMBOL: book(103.5, ts=now), "NSE:NIFTY 50": 25728.55},
        report={"trade_date": "2026-12-21", "regime": {}, "watchlist": {"items": []}},
    )
    assert session._reconcile_ok is False
    assert snap["reconcile_ok"] is False
    assert snap["trades_today"] == 0
    assert session.paper.positions() == []
    assert session.status == "reconcile_error"
