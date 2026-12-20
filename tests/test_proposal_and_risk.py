from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from trader.risk.engine import RiskEngine, RiskState
from trader.schemas.proposal import TradeProposal
from trader.strategy.regime import classify_regime

IST = ZoneInfo("Asia/Kolkata")


def make_proposal(**kwargs) -> TradeProposal:
    now = datetime(2026, 12, 21, 10, 0, tzinfo=IST)
    data = dict(
        instrument="NSE:INFY",
        book="cash_mis",
        side="BUY",
        entry_price=1500,
        stop_loss=1490,
        target=1520,
        thesis="ORB long with volume",
        evidence=["bars:NSE:INFY", "setup:opening_range_breakout"],
        invalidation="close back below OR high",
        confidence=0.55,
        setup="opening_range_breakout",
        created_at=now,
        expires_at=now + timedelta(seconds=60),
    )
    data.update(kwargs)
    return TradeProposal(**data)


def test_agents_cannot_set_quantity():
    with pytest.raises(ValidationError):
        make_proposal(quantity=10)


def test_option_writing_forbidden():
    with pytest.raises(ValidationError):
        make_proposal(
            instrument="NFO:NIFTY26D2325900CE",
            book="index_option",
            side="SELL",
            entry_price=80,
            stop_loss=60,
            target=110,
        )


def test_risk_sizes_from_stop_and_capital():
    engine = RiskEngine()
    state = RiskState(capital=100_000, cash=100_000, peak_equity=100_000)
    regime = classify_regime("2026-12-21", 0.8)
    decision = engine.evaluate(
        make_proposal(),
        state,
        regime=regime,
        last_price=1500,
        now=datetime(2026, 12, 21, 10, 0, tzinfo=IST),
    )
    assert decision.action in {"approve", "resize"}
    assert decision.quantity > 0
    assert decision.quantity * 10 <= 500 + 10  # 0.5% of 1L is 500 risk, stop=10
    assert decision.notional <= 20_000 + 1500


def test_kill_switch_rejects():
    engine = RiskEngine()
    state = RiskState(capital=100_000, cash=100_000, kill_switch=True)
    decision = engine.evaluate(
        make_proposal(),
        state,
        now=datetime(2026, 12, 21, 10, 0, tzinfo=IST),
    )
    assert decision.action == "reject"


def test_option_skipped_when_premium_too_high():
    engine = RiskEngine()
    state = RiskState(capital=100_000, cash=100_000, peak_equity=100_000)
    proposal = make_proposal(
        instrument="NFO:NIFTY26D2325900CE",
        book="index_option",
        side="BUY",
        entry_price=200,
        stop_loss=160,
        target=260,
    )
    decision = engine.evaluate(
        proposal,
        state,
        last_price=200,
        option_lot=65,
        now=datetime(2026, 12, 21, 10, 0, tzinfo=IST),
    )
    # 200 * 65 = 13000 > 12% of 1L
    assert decision.action == "reject"


def test_atm_option_fits_defined_risk_budget():
    engine = RiskEngine()
    state = RiskState(capital=100_000, cash=100_000, peak_equity=100_000)
    proposal = make_proposal(
        instrument="NFO:NIFTY26D2325900CE",
        book="index_option",
        side="BUY",
        entry_price=120,
        stop_loss=96,
        target=156,
    )
    decision = engine.evaluate(
        proposal,
        state,
        regime=classify_regime("2026-12-21", 0.8),
        last_price=120,
        option_lot=65,
        now=datetime(2026, 12, 21, 10, 0, tzinfo=IST),
    )
    assert decision.action == "approve"
    assert decision.quantity == 65


def test_bear_regime_blocks_cash_long():
    engine = RiskEngine()
    state = RiskState(capital=100_000, cash=100_000, peak_equity=100_000)
    regime = classify_regime("2026-12-21", -0.9)
    decision = engine.evaluate(
        make_proposal(),
        state,
        regime=regime,
        last_price=1500,
        now=datetime(2026, 12, 21, 10, 0, tzinfo=IST),
    )
    assert decision.action == "reject"
