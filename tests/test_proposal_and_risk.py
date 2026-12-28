from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from trader.backtest.costs import apply_slippage
from trader.risk.engine import OpenRisk, RiskEngine, RiskState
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


def test_banknifty_monthly_call_allowed():
    proposal = make_proposal(
        instrument="NFO:BANKNIFTY26DEC52000CE",
        book="index_option",
        side="BUY",
        entry_price=320,
        stop_loss=304,
        target=352,
    )
    assert proposal.instrument.endswith("CE")


def test_banknifty_put_allowed():
    proposal = make_proposal(
        instrument="NFO:BANKNIFTY26DEC52000PE",
        book="index_option",
        side="BUY",
        entry_price=320,
        stop_loss=304,
        target=352,
    )
    assert proposal.instrument.endswith("PE")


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
        stop_loss=114,
        target=132,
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


def test_three_option_positions_allowed_fourth_blocked():
    engine = RiskEngine()
    now = datetime(2026, 12, 21, 10, 0, tzinfo=IST)
    open_positions = [
        OpenRisk("NFO:NIFTY26D2325900CE", "index_option", "BUY", 65, 390.0, 7800.0),
        OpenRisk("NFO:NIFTY26D2325900PE", "index_option", "BUY", 65, 325.0, 6500.0),
        OpenRisk("NFO:BANKNIFTY26DEC52000CE", "index_option", "BUY", 30, 480.0, 9600.0),
    ]
    proposal = make_proposal(
        instrument="NFO:NIFTY26D2325950CE",
        book="index_option",
        side="BUY",
        entry_price=90,
        stop_loss=85.5,
        target=99,
    )
    blocked = engine.evaluate(
        proposal,
        RiskState(
            capital=100_000,
            cash=70_000,
            peak_equity=100_000,
            open_positions=open_positions,
        ),
        last_price=90,
        option_lot=65,
        now=now,
    )
    assert blocked.action == "reject"
    allowed = engine.evaluate(
        proposal,
        RiskState(
            capital=100_000,
            cash=85_000,
            peak_equity=100_000,
            open_positions=open_positions[:2],
        ),
        last_price=90,
        option_lot=65,
        now=now,
    )
    assert allowed.action == "approve"


def test_option_premium_and_cash_use_ask_fill():
    engine = RiskEngine()
    now = datetime(2026, 12, 21, 10, 0, tzinfo=IST)
    proposal = make_proposal(
        instrument="NFO:NIFTY26D2325900CE",
        book="index_option",
        side="BUY",
        entry_price=184.4,
        stop_loss=175.18,
        target=202.84,
    )
    fill = apply_slippage(184.4, "BUY")
    assert 184.4 * 65 < 12_000
    assert fill * 65 > 11_990
    cash_reject = engine.evaluate(
        proposal,
        RiskState(capital=100_000, cash=11_990, peak_equity=100_000),
        last_price=fill,
        option_lot=65,
        now=now,
    )
    assert cash_reject.action == "reject"
    assert any("cash" in r for r in cash_reject.reasons)
    cap_reject = engine.evaluate(
        make_proposal(
            instrument="NFO:NIFTY26D2325900CE",
            book="index_option",
            side="BUY",
            entry_price=184.55,
            stop_loss=175.32,
            target=203.0,
        ),
        RiskState(capital=100_000, cash=100_000, peak_equity=100_000),
        last_price=apply_slippage(184.55, "BUY"),
        option_lot=65,
        now=now,
    )
    assert 184.55 * 65 < 12_000
    assert apply_slippage(184.55, "BUY") * 65 > 12_000
    assert cap_reject.action == "reject"
    assert any("budget" in r for r in cap_reject.reasons)


def test_option_price_band_uses_ask_fill():
    engine = RiskEngine()
    proposal = make_proposal(
        instrument="NFO:NIFTY26D2325900CE",
        book="index_option",
        side="BUY",
        entry_price=100,
        stop_loss=95,
        target=110,
    )
    decision = engine.evaluate(
        proposal,
        RiskState(capital=100_000, cash=100_000, peak_equity=100_000),
        last_price=apply_slippage(103.0, "BUY"),
        option_lot=65,
        now=datetime(2026, 12, 21, 10, 0, tzinfo=IST),
    )
    assert decision.action == "reject"
    assert any("tolerance" in r for r in decision.reasons)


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
