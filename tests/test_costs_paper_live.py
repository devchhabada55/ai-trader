from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from trader.backtest.costs import equity_round_trip_cost, option_round_trip_cost
from trader.config import reload_settings
from trader.execution.broker import OrderIntent
from trader.execution.kite_client import KiteGateway
from trader.execution.kite_executor import KiteExecutor, LiveOrderBlocked
from trader.execution.paper import PaperBroker
from trader.execution.rate_limit import OrderRateLimiter
from trader.execution.session_store import SessionStore
from tests.fakes import FakeKite

IST = ZoneInfo("Asia/Kolkata")


def test_equity_costs_include_brokerage_and_stt():
    costs = equity_round_trip_cost(20_000, 20_200)
    assert costs["brokerage"] > 0
    assert costs["stt"] > 0
    assert costs["total"] > costs["brokerage"]


def test_option_costs_flat_brokerage():
    costs = option_round_trip_cost(2000, 2400)
    assert costs["brokerage"] == 40


def test_option_round_trip_excludes_extra_slippage():
    costs = option_round_trip_cost(2000, 2400)
    expected = (
        costs["brokerage"]
        + costs["stt"]
        + costs["exchange"]
        + costs["sebi"]
        + costs["stamp"]
        + costs["gst"]
    )
    assert costs["slippage"] == 0
    assert costs["total"] == pytest.approx(expected)


def test_paper_idempotent_and_flatten():
    broker = PaperBroker(100_000)
    intent = OrderIntent(
        proposal_id="p1",
        instrument="NSE:INFY",
        side="BUY",
        quantity=2,
        price=1500,
        product="MIS",
        idempotency_key="same",
    )
    a = broker.place(intent, last_price=1500)
    b = broker.place(intent, last_price=1500)
    assert a == b
    assert len(broker.positions()) == 1
    broker.flatten_all({"NSE:INFY": 1510})
    assert broker.positions() == []


def test_rate_limiter_blocks_burst():
    limiter = OrderRateLimiter(per_second=2, per_minute=10, per_day=10)
    assert limiter.allow(100.0)
    assert limiter.allow(100.1)
    assert limiter.allow(100.2) is False


def test_live_executor_blocked_by_default(tmp_db, monkeypatch):
    monkeypatch.setenv("LIVE_ORDERS_ENABLED", "false")
    monkeypatch.setenv("PAPER_LOOP_CLEAN", "false")
    monkeypatch.setenv("AUTONOMY_LEVEL", "L1")
    reload_settings()
    store = SessionStore(tmp_db)
    store.save("access-xyz", "AB1234", login_at=datetime(2026, 12, 21, 8, 0, tzinfo=IST))
    gateway = KiteGateway(kite=FakeKite(), store=store)
    executor = KiteExecutor(gateway)
    intent = OrderIntent(
        proposal_id="p1",
        instrument="NSE:INFY",
        side="BUY",
        quantity=10,
        price=1500,
        product="MIS",
    )
    with pytest.raises(LiveOrderBlocked):
        executor.place(intent, approved=True)
