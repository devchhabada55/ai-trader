"""Step 3A production safety: timestamps, instrument master, flatten routing, incomplete risk."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from trader.data.instruments import InstrumentStore
from trader.db import get_conn
from trader.execution.broker import OrderIntent
from trader.execution.kite_client import KiteGateway
from trader.execution.paper import PaperBroker
from trader.execution.session_store import SessionStore
from trader.interfaces.app import create_app
from trader.interfaces.telegram_bot import route_telegram_kill
from trader.ops.pipeline import TradingPipeline
from trader.paper.journal import PaperJournal
from trader.paper.quotes import validate_entry_quote
from trader.paper.session import PaperSession
from trader.strategy.regime import classify_regime
from trader.strategy.setups import Bar
from tests.fakes import FakeKite, book, seed_common_paper_contracts, seed_nfo_contract

IST = ZoneInfo("Asia/Kolkata")
SYMBOL = "NFO:NIFTY26D2225750CE"
OTHER = "NFO:NIFTY26D2225800CE"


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


def _closed_at(bars):
    return bars[-1].ts + timedelta(minutes=5)


def _open_restored_ce(tmp_db):
    journal = PaperJournal(tmp_db)
    journal.open_trade(
        {
            "trade_id": "open-1",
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
    return session, journal


def test_missing_production_quote_timestamp_is_rejected():
    now = datetime(2026, 12, 21, 9, 45, tzinfo=IST)
    quote = {"last": 100.0, "bid": 99.8, "ask": 100.2}
    res = validate_entry_quote(quote, now=now, max_spread_pct=1.5, max_age_seconds=120)
    assert not res.ok
    assert "missing quote timestamp" in (res.reason or "")


def test_stale_production_quote_timestamp_is_rejected():
    now = datetime(2026, 12, 21, 9, 45, tzinfo=IST)
    stale = book(100.0, bid=99.8, ask=100.2, ts=now - timedelta(seconds=180))
    res = validate_entry_quote(stale, now=now, max_spread_pct=1.5, max_age_seconds=120)
    assert not res.ok
    assert "stale" in (res.reason or "")


def test_missing_timestamp_blocks_paper_entry(tmp_db):
    session = PaperSession(paper=PaperBroker(100_000), journal=PaperJournal(tmp_db))
    seed_common_paper_contracts(session.instruments)
    bars = _orb_bars()
    now = _closed_at(bars)
    snap = session.step(
        now=now,
        bars_by_symbol={SYMBOL: bars, "NSE:NIFTY 50": bars},
        prices={SYMBOL: book(103.5), "NSE:NIFTY 50": 25728.55},
        report=_report(),
    )
    assert snap["trades_today"] == 0
    assert session.paper.positions() == []
    reasons = " ".join(s.get("reason") or "" for s in session.journal.signals_on("2026-12-21"))
    assert "timestamp" in reasons


def test_missing_instrument_master_row_rejects_nfo_entry(tmp_db):
    session = PaperSession(paper=PaperBroker(100_000), journal=PaperJournal(tmp_db))
    bars = _orb_bars()
    now = _closed_at(bars)
    snap = session.step(
        now=now,
        bars_by_symbol={SYMBOL: bars, "NSE:NIFTY 50": bars},
        prices={SYMBOL: book(103.5, ts=now), "NSE:NIFTY 50": 25728.55},
        report=_report(),
    )
    assert snap["trades_today"] == 0
    assert session.paper.positions() == []
    ok, reason, row = session.instruments.validate_contract(SYMBOL, today=now.date())
    assert not ok
    assert row is None
    assert "missing instrument-master" in (reason or "")


def test_invalid_expired_ambiguous_and_valid_contracts(tmp_db):
    store = InstrumentStore(tmp_db)
    now = datetime(2026, 12, 21, 10, 0, tzinfo=IST)
    seed_nfo_contract(store, SYMBOL, lot_size=65, expiry="2026-12-22", token=11, strike=25750)
    ok, reason, row = store.validate_contract(SYMBOL, today=now.date())
    assert ok, reason
    assert row is not None
    assert int(row["lot_size"]) == 65
    assert str(row["expiry"])[:10] == "2026-12-22"
    assert int(row["instrument_token"]) == 11

    store.replace_all(
        [
            {
                "instrument_token": 1,
                "exchange": "NSE",
                "tradingsymbol": "NIFTY 50",
                "name": "NIFTY 50",
                "instrument_type": "EQ",
                "segment": "INDICES",
                "lot_size": 1,
                "expiry": None,
            },
            {
                "instrument_token": 11,
                "exchange": "NFO",
                "tradingsymbol": "NIFTY26D2225750CE",
                "name": "NIFTY",
                "instrument_type": "CE",
                "segment": "NFO-OPT",
                "lot_size": 65,
                "expiry": "2026-12-15",
                "strike": 25750,
            },
        ]
    )
    ok_exp, reason_exp, _ = store.validate_contract(SYMBOL, today=now.date())
    assert not ok_exp
    assert "expired" in (reason_exp or "")

    seed_nfo_contract(store, SYMBOL, lot_size=65, expiry="2026-12-22", token=11, strike=25750)
    with get_conn(tmp_db) as conn:
        conn.execute(
            """
            INSERT INTO instruments (
                instrument_token, exchange, tradingsymbol, name, instrument_type,
                segment, lot_size, tick_size, expiry, strike, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(exchange, tradingsymbol) DO UPDATE SET
                instrument_token=excluded.instrument_token,
                name=excluded.name,
                instrument_type=excluded.instrument_type,
                segment=excluded.segment,
                lot_size=excluded.lot_size,
                tick_size=excluded.tick_size,
                expiry=excluded.expiry,
                strike=excluded.strike,
                updated_at=excluded.updated_at
            """,
            (11, "NFO", "NIFTY26D2225800CE", "NIFTY", "CE", "NFO-OPT", 65, 0.05, "2026-12-22", 25800, now.isoformat()),
        )
    ok_amb, reason_amb, _ = store.validate_contract(SYMBOL, today=now.date())
    assert not ok_amb
    assert "ambiguous" in (reason_amb or "")

    with get_conn(tmp_db) as conn:
        conn.execute("DELETE FROM instruments WHERE tradingsymbol='NIFTY26D2225800CE'")
        conn.execute("UPDATE instruments SET lot_size=0 WHERE tradingsymbol='NIFTY26D2225750CE'")
    ok_lot, reason_lot, _ = store.validate_contract(SYMBOL, today=now.date())
    assert not ok_lot
    assert "lot size" in (reason_lot or "")


def test_dashboard_kill_routes_to_paper_session_and_keeps_unquoted_positions(tmp_db, monkeypatch):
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
    assert session.kill.active()
    assert session.paper.positions()
    assert journal.open_trades()
    session.emergency_flatten(
        "dashboard kill",
        prices={SYMBOL: book(101.0, bid=100.8, ask=101.2)},
        now=datetime(2026, 12, 21, 10, 0, tzinfo=IST),
    )
    assert session.paper.positions() == []
    assert journal.open_trades() == []


def test_telegram_kill_routes_to_paper_session_and_unavailable_quotes_keep_journal(tmp_db):
    session, journal = _open_restored_ce(tmp_db)
    snap = route_telegram_kill(session, "telegram kill")
    assert session.kill.active()
    assert session.paper.positions()
    assert journal.open_trades()
    assert snap["open_positions"]
    session.emergency_flatten(
        "telegram kill",
        prices={SYMBOL: book(101.0, bid=100.8, ask=101.2)},
        now=datetime(2026, 12, 21, 10, 0, tzinfo=IST),
    )
    assert session.paper.positions() == []
    assert journal.open_trades() == []
    closed = journal.trades_on("2026-12-21")[0]
    assert closed["exit_reason"] == "telegram kill"


def test_pipeline_flatten_without_paper_session_does_not_close_broker(tmp_db):
    pipe = TradingPipeline(tmp_db)
    pipe.paper.place(
        OrderIntent(
            proposal_id="p1",
            instrument="NSE:INFY",
            side="BUY",
            quantity=2,
            price=1500,
            product="MIS",
            idempotency_key="pipe-open",
        ),
        last_price=1500,
    )
    ids = pipe.flatten("telegram kill", prices={"NSE:INFY": 1500})
    assert ids == []
    assert pipe.paper.positions()


def test_dashboard_shows_incomplete_risk_and_blocks_entries(tmp_db, monkeypatch):
    monkeypatch.setenv("DASHBOARD_USERNAME", "admin")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "change-me")
    from trader.config import reload_settings

    reload_settings()
    session, journal = _open_restored_ce(tmp_db)
    seed_common_paper_contracts(session.instruments)
    bars = _orb_bars()
    now = datetime(2026, 12, 21, 10, 0, tzinfo=IST)
    snap = session.step(
        now=now,
        bars_by_symbol={SYMBOL: bars, OTHER: bars, "NSE:NIFTY 50": bars},
        prices={OTHER: book(103.5, ts=now), "NSE:NIFTY 50": 25728.55},
        report=_report(),
    )
    assert snap["risk_complete"] is False
    assert snap["risk_status"] == "incomplete"
    assert snap["unrealized_pnl"] is None
    assert snap["equity"] is None
    assert SYMBOL in snap["missing_marks"]
    assert session.paper.positions()
    assert OTHER not in {pos.instrument for pos in session.paper.positions()}
    assert journal.trades_on("2026-12-21")[0]["status"] == "open"

    app = create_app(paper_session=session, start_paper_loop=False)
    client = TestClient(app)
    page = client.get("/paper", auth=("admin", "change-me"))
    api = client.get("/api/paper", auth=("admin", "change-me"))
    assert page.status_code == 200
    assert "incomplete" in page.text
    assert SYMBOL in page.text
    assert "Missing marks" in page.text
    payload = api.json()
    assert payload["risk_complete"] is False
    assert payload["unrealized_pnl"] is None
    assert SYMBOL in payload["missing_marks"]

    recovered = session.step(
        now=now + timedelta(minutes=5),
        bars_by_symbol={SYMBOL: bars, "NSE:NIFTY 50": bars},
        prices={SYMBOL: book(101.0, bid=100.8, ask=101.2, ts=now + timedelta(minutes=5)), "NSE:NIFTY 50": 25728.55},
        report=_report(),
    )
    assert recovered["risk_complete"] is True
    assert recovered["unrealized_pnl"] is not None
    assert session.paper.positions()
