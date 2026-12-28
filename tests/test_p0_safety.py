from datetime import datetime, timedelta
from threading import Event, Thread
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from trader.backtest.costs import apply_slippage
from trader.data.candles import completed_candles, is_bar_complete
from trader.db import get_conn
from trader.execution.broker import OrderIntent
from trader.execution.kite_client import KiteGateway
from trader.execution.paper import PaperBroker
from trader.execution.session_store import SessionStore
from trader.interfaces.app import create_app
from trader.paper.journal import PaperJournal
from trader.paper.session import PaperSession
from trader.strategy.mtf import resample
from trader.strategy.regime import classify_regime
from trader.strategy.setups import Bar, SetupEngine
from tests.fakes import FakeKite, book

IST = ZoneInfo("Asia/Kolkata")
SYMBOL = "NFO:NIFTY26D2225750CE"


def _report(change=0.8):
    return {
        "trade_date": "2026-12-21",
        "watchlist": {
            "items": [
                {"instrument": "NSE:NIFTY 50", "excluded": False},
                {"instrument": "NSE:NIFTY BANK", "excluded": False},
            ]
        },
        "regime": classify_regime("2026-12-21", change).model_dump(),
        "event_cards": [],
        "sources": ["test"],
    }


def _orb_bars():
    start = datetime(2026, 12, 21, 9, 15, tzinfo=IST)
    bars = []
    for i in range(3):
        bars.append(Bar(start + timedelta(minutes=5 * i), 100, 102, 99.5, 101, 10000))
    bars.append(Bar(start + timedelta(minutes=15), 101, 101.4, 100.8, 101.1, 9000))
    bars.append(Bar(start + timedelta(minutes=20), 101.2, 104, 101.0, 103.5, 25000))
    return bars


def _open_restored_ce(tmp_db, entry=100.0, stop=95.0, target=110.0):
    journal = PaperJournal(tmp_db)
    journal.open_trade(
        {
            "trade_id": "open-1",
            "trade_date": "2026-12-21",
            "instrument": SYMBOL,
            "side": "BUY",
            "setup": "opening_range_breakout",
            "quantity": 65,
            "entry": entry,
            "stop_loss": stop,
            "target": target,
            "research": {"thesis": "Restored long CE."},
        }
    )
    session = PaperSession(paper=PaperBroker(100_000), journal=journal)
    return session, journal


def test_kill_switch_flattens_with_valid_bid(tmp_db):
    session, journal = _open_restored_ce(tmp_db)
    session.kill.engage("test")
    now = datetime(2026, 12, 21, 10, 0, tzinfo=IST)
    snap = session.step(
        now=now,
        bars_by_symbol={SYMBOL: _orb_bars(), "NSE:NIFTY 50": _orb_bars()},
        prices={SYMBOL: book(101.0, bid=100.8, ask=101.2), "NSE:NIFTY 50": 25728.55},
        report=_report(),
    )
    assert snap["status"] == "killed"
    assert session.paper.positions() == []
    assert journal.open_trades() == []
    closed = journal.trades_on("2026-12-21")[0]
    assert closed["status"] == "closed"
    assert closed["exit_reason"] == "kill switch"
    assert closed["exit_price"] == pytest.approx(apply_slippage(100.8, "SELL"))
    assert snap["open_positions"] == []


def test_kill_switch_without_valid_bid_keeps_position_open(tmp_db):
    session, journal = _open_restored_ce(tmp_db)
    session.kill.engage("test")
    now = datetime(2026, 12, 21, 10, 0, tzinfo=IST)
    snap = session.step(
        now=now,
        bars_by_symbol={SYMBOL: _orb_bars(), "NSE:NIFTY 50": _orb_bars()},
        prices={"NSE:NIFTY 50": 25728.55},
        report=_report(),
    )
    assert snap["status"] == "killed"
    assert session.paper.positions()
    assert journal.open_trades()
    assert journal.trades_on("2026-12-21")[0]["status"] == "open"
    assert "no valid exit quote" in (snap.get("last_error") or "").lower() or "No bid or last price" in (
        snap.get("last_error") or ""
    )
    assert snap["open_positions"]


def test_emergency_flatten_closes_journal(tmp_db):
    session, journal = _open_restored_ce(tmp_db)
    now = datetime(2026, 12, 21, 10, 0, tzinfo=IST)
    snap = session.emergency_flatten(
        "dashboard kill",
        prices={SYMBOL: book(101.0, bid=100.8, ask=101.2)},
        now=now,
    )
    assert session.paper.positions() == []
    closed = journal.trades_on("2026-12-21")[0]
    assert closed["status"] == "closed"
    assert closed["exit_reason"] == "dashboard kill"
    assert closed["exit_price"] == pytest.approx(apply_slippage(100.8, "SELL"))
    assert snap["open_positions"] == []
    assert journal.open_trades() == []


def test_failed_flatten_does_not_fabricate_price(tmp_db):
    session, journal = _open_restored_ce(tmp_db)
    before_fills = len(session.paper.fills)
    snap = session.emergency_flatten("dashboard kill", prices={}, now=datetime(2026, 12, 21, 10, 0, tzinfo=IST))
    assert session.paper.positions()
    assert session.paper.positions()[0].average_price == 100.0
    assert len(session.paper.fills) == before_fills
    assert journal.open_trades()
    assert journal.trades_on("2026-12-21")[0]["exit_price"] is None
    assert snap["open_positions"]
    broker = PaperBroker(100_000)
    broker.place(
        OrderIntent(
            proposal_id="p1",
            instrument="NSE:INFY",
            side="BUY",
            quantity=2,
            price=1500,
            product="MIS",
            idempotency_key="keep-open",
        ),
        last_price=1500,
    )
    broker.flatten_all()
    assert broker.positions()
    assert len(broker.fills) == 1


def test_dashboard_flatten_and_paper_loop_cannot_race(tmp_db):
    session, journal = _open_restored_ce(tmp_db)
    session.kill.engage("race")
    started = Event()
    release = Event()
    original = session.paper.place

    def slow_place(*args, **kwargs):
        started.set()
        release.wait(timeout=2)
        return original(*args, **kwargs)

    session.paper.place = slow_place  # type: ignore[method-assign]
    now = datetime(2026, 12, 21, 10, 0, tzinfo=IST)
    prices = {SYMBOL: book(101.0, bid=100.8, ask=101.2), "NSE:NIFTY 50": 25728.55}
    errors: list[BaseException] = []

    def loop_step():
        try:
            session.step(
                now=now,
                bars_by_symbol={SYMBOL: _orb_bars(), "NSE:NIFTY 50": _orb_bars()},
                prices=prices,
                report=_report(),
            )
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    def dashboard_flatten():
        try:
            started.wait(timeout=2)
            session.emergency_flatten("dashboard kill", prices=prices, now=now)
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    worker = Thread(target=loop_step)
    flattener = Thread(target=dashboard_flatten)
    worker.start()
    flattener.start()
    assert started.wait(timeout=2)
    release.set()
    worker.join(timeout=3)
    flattener.join(timeout=3)
    assert errors == []
    assert session.paper.positions() == []
    assert journal.open_trades() == []
    closed = [row for row in journal.trades_on("2026-12-21") if row["status"] == "closed"]
    assert len(closed) == 1
    exit_fills = [fill for fill in session.paper.fills if fill.side == "SELL"]
    assert len(exit_fills) == 1


def test_dashboard_kill_uses_paper_session_flatten(tmp_db, monkeypatch):
    monkeypatch.setenv("DASHBOARD_USERNAME", "admin")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "change-me")
    from trader.config import reload_settings

    reload_settings()
    session, journal = _open_restored_ce(tmp_db)
    store = SessionStore(tmp_db)
    gateway = KiteGateway(kite=FakeKite(), store=store)
    app = create_app(gateway=gateway, paper_session=session, start_paper_loop=False)
    client = TestClient(app)
    res = client.post("/kill", auth=("admin", "change-me"), follow_redirects=True)
    assert res.status_code == 200
    assert session.paper.positions()
    assert journal.open_trades()
    session.emergency_flatten(
        "dashboard kill",
        prices={SYMBOL: book(101.0, bid=100.8, ask=101.2)},
        now=datetime(2026, 12, 21, 10, 0, tzinfo=IST),
    )
    assert session.paper.positions() == []
    assert journal.open_trades() == []


def test_forming_five_minute_candle_is_excluded():
    start = datetime(2026, 12, 21, 9, 15, tzinfo=IST)
    rows = []
    bars = []
    for i in range(6):
        ts = start + timedelta(minutes=5 * i)
        close = 101.0 if i < 5 else 130.0
        high = 102.0 if i < 5 else 131.0
        bars.append(Bar(ts, 100, high, 99.5, close, 25000 if i == 5 else 10000))
        rows.append({"ts": ts.isoformat(), "open": 100, "high": high, "low": 99.5, "close": close, "volume": 10000})
    now = datetime(2026, 12, 21, 9, 42, tzinfo=IST)
    assert is_bar_complete(bars[-1].ts, now, 5) is False
    kept = completed_candles(rows, now, "5minute")
    assert kept[-1]["ts"] == bars[-2].ts.isoformat()
    proposals = SetupEngine().evaluate(
        SYMBOL,
        bars,
        classify_regime("2026-12-21", 0.8),
        now=now,
        book="index_option",
    )
    assert all(item.entry_price != 130.0 for item in proposals)


def test_incomplete_ten_minute_candle_is_excluded():
    start = datetime(2026, 12, 21, 9, 15, tzinfo=IST)
    bars = [
        Bar(start, 100, 101, 99, 100.5, 10000),
        Bar(start + timedelta(minutes=5), 100.5, 102, 100, 101.5, 11000),
        Bar(start + timedelta(minutes=10), 101.5, 103, 101, 102.5, 12000),
    ]
    now = datetime(2026, 12, 21, 9, 32, tzinfo=IST)
    ten = resample(bars, 10, now=now)
    assert [bar.ts for bar in ten] == [start]
    assert ten[0].close == 101.5


def test_incomplete_fifteen_minute_candle_is_excluded():
    start = datetime(2026, 12, 21, 9, 15, tzinfo=IST)
    bars = [
        Bar(start + timedelta(minutes=5 * i), 100 + i, 101 + i, 99 + i, 100.5 + i, 10000)
        for i in range(4)
    ]
    now = datetime(2026, 12, 21, 9, 32, tzinfo=IST)
    fifteen = resample(bars, 15, now=now)
    assert [bar.ts for bar in fifteen] == [start]
    assert fifteen[0].close == bars[2].close


def test_opening_range_uses_0915_to_0930_timestamps():
    start = datetime(2026, 12, 21, 9, 15, tzinfo=IST)
    bars = [
        Bar(start, 100, 110, 99, 101, 10000),
        Bar(start + timedelta(minutes=5), 101, 111, 100, 102, 10000),
        Bar(start + timedelta(minutes=10), 102, 112, 101, 103, 10000),
        Bar(start + timedelta(minutes=15), 103, 104, 90, 91, 10000),
        Bar(start + timedelta(minutes=20), 91, 92, 80, 81, 10000),
        Bar(start + timedelta(minutes=25), 120, 130, 119, 125, 25000),
    ]
    now = datetime(2026, 12, 21, 9, 45, tzinfo=IST)
    proposals = SetupEngine().evaluate(
        SYMBOL,
        bars,
        classify_regime("2026-12-21", 0.8),
        now=now,
        book="index_option",
    )
    orb = [item for item in proposals if item.setup == "opening_range_breakout"]
    assert orb
    assert orb[0].entry_price == 125
    late_only = bars[3:]
    late = SetupEngine().evaluate(
        SYMBOL,
        late_only,
        classify_regime("2026-12-21", 0.8),
        now=now,
        book="index_option",
    )
    assert all(item.setup != "opening_range_breakout" for item in late)


def test_missing_opening_range_candles_reject_setup(tmp_db):
    start = datetime(2026, 12, 21, 9, 15, tzinfo=IST)
    bars = [
        Bar(start, 100, 102, 99.5, 101, 10000),
        Bar(start + timedelta(minutes=10), 101, 102, 99.5, 101, 10000),
        Bar(start + timedelta(minutes=15), 101, 101.4, 100.8, 101.1, 9000),
        Bar(start + timedelta(minutes=20), 101.2, 104, 101.0, 103.5, 25000),
    ]
    now = datetime(2026, 12, 21, 9, 40, tzinfo=IST)
    proposals = SetupEngine().evaluate(
        SYMBOL,
        bars,
        classify_regime("2026-12-21", 0.8),
        now=now,
        book="index_option",
    )
    assert all(item.setup != "opening_range_breakout" for item in proposals)
    with get_conn(tmp_db) as conn:
        rows = conn.execute(
            "SELECT payload FROM audit_log WHERE kind='setup_rejected' ORDER BY created_at DESC"
        ).fetchall()
    assert rows
    assert "missing opening-range candles" in rows[0]["payload"]
    assert "09:20" in rows[0]["payload"]


def test_existing_stop_and_target_behavior_unchanged(tmp_db):
    session, journal = _open_restored_ce(tmp_db)
    now = datetime(2026, 12, 21, 10, 0, tzinfo=IST)
    session.step(
        now=now,
        bars_by_symbol={SYMBOL: _orb_bars(), "NSE:NIFTY 50": _orb_bars()},
        prices={SYMBOL: book(90.0, bid=90.0, ask=90.2), "NSE:NIFTY 50": 25728.55},
        report=_report(),
    )
    closed = journal.trades_on("2026-12-21")[0]
    assert closed["exit_reason"] == "stop"
    assert closed["exit_price"] == pytest.approx(apply_slippage(90.0, "SELL"))
    assert closed["exit_price"] < 95.0

    journal = PaperJournal(tmp_db)
    journal.open_trade(
        {
            "trade_id": "open-2",
            "trade_date": "2026-12-21",
            "instrument": SYMBOL,
            "side": "BUY",
            "setup": "opening_range_breakout",
            "quantity": 65,
            "entry": 100.0,
            "stop_loss": 95.0,
            "target": 110.0,
            "research": {"thesis": "Restored long CE."},
        }
    )
    session = PaperSession(paper=PaperBroker(100_000), journal=journal)
    session.step(
        now=now,
        bars_by_symbol={SYMBOL: _orb_bars(), "NSE:NIFTY 50": _orb_bars()},
        prices={SYMBOL: book(118.0, bid=118.0, ask=118.2), "NSE:NIFTY 50": 25728.55},
        report=_report(),
    )
    closed = next(row for row in journal.trades_on("2026-12-21") if row["trade_id"] == "open-2")
    assert closed["exit_reason"] == "target"
    assert closed["exit_price"] == pytest.approx(apply_slippage(110.0, "SELL"))
