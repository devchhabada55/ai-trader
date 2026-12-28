from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from trader.backtest.costs import apply_slippage
from trader.execution.paper import PaperBroker
from trader.paper.account import closed_trade_pnl
from trader.paper.journal import PaperJournal
from trader.paper.session import PaperSession
from trader.risk.engine import OpenRisk, RiskEngine, RiskState
from trader.schemas.proposal import TradeProposal
from trader.strategy.regime import classify_regime
from trader.strategy.setups import Bar
from tests.fakes import book, seed_common_paper_contracts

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


def _open_row(trade_id, instrument, entry=100.0, stop=95.0, target=110.0, qty=65):
    return {
        "trade_id": trade_id,
        "trade_date": "2026-12-21",
        "instrument": instrument,
        "side": "BUY",
        "setup": "opening_range_breakout",
        "quantity": qty,
        "entry": entry,
        "stop_loss": stop,
        "target": target,
        "research": {"thesis": "Restored long CE."},
    }


def _proposal(**kwargs) -> TradeProposal:
    now = datetime(2026, 12, 21, 10, 0, tzinfo=IST)
    data = dict(
        instrument=SYMBOL,
        book="index_option",
        side="BUY",
        entry_price=100,
        stop_loss=95,
        target=110,
        thesis="ORB long",
        evidence=["bars", "setup"],
        invalidation="lose stop",
        confidence=0.55,
        setup="opening_range_breakout",
        created_at=now,
        expires_at=now + timedelta(seconds=60),
    )
    data.update(kwargs)
    return TradeProposal(**data)


def _enter_and_maybe_exit(tmp_db, exit_bid=None):
    journal = PaperJournal(tmp_db)
    session = PaperSession(paper=PaperBroker(100_000), journal=journal)
    seed_common_paper_contracts(session.instruments)
    bars = _orb_bars()
    now = _closed_at(bars)
    session.step(
        now=now,
        bars_by_symbol={SYMBOL: bars, "NSE:NIFTY 50": bars},
        prices={SYMBOL: book(103.5, ts=now), "NSE:NIFTY 50": 25728.55},
        report=_report(),
    )
    if exit_bid is not None:
        session.step(
            now=now + timedelta(minutes=5),
            bars_by_symbol={SYMBOL: bars, "NSE:NIFTY 50": bars},
            prices={SYMBOL: book(exit_bid, bid=exit_bid, ask=exit_bid + 0.2, ts=now + timedelta(minutes=5)), "NSE:NIFTY 50": 25728.55},
            report=_report(),
        )
    return session, journal


def test_restart_after_one_closed_trade(tmp_db):
    session, journal = _enter_and_maybe_exit(tmp_db, exit_bid=120.0)
    closed = journal.trades_on("2026-12-21")[0]
    assert closed["status"] == "closed"
    cash = session.paper.cash
    pnl = session.paper.realized_pnl
    restored = PaperSession(paper=PaperBroker(100_000), journal=PaperJournal(tmp_db))
    assert restored.paper.positions() == []
    assert restored.paper.realized_pnl == pytest.approx(pnl)
    assert restored.paper.cash == pytest.approx(cash)
    assert restored.journal.realized_pnl() == pytest.approx(closed["pnl"])
    assert restored._reconcile_ok is True


def test_restart_with_one_open_trade(tmp_db):
    session, journal = _enter_and_maybe_exit(tmp_db)
    pos = session.paper.positions()[0]
    cash = session.paper.cash
    restored = PaperSession(paper=PaperBroker(100_000), journal=PaperJournal(tmp_db))
    assert len(restored.paper.positions()) == 1
    opened = restored.paper.positions()[0]
    assert opened.instrument == pos.instrument
    assert opened.quantity == pos.quantity
    assert opened.average_price == pytest.approx(pos.average_price)
    assert opened.stop_loss == pos.stop_loss
    assert opened.target == pos.target
    assert opened.proposal_id == journal.open_trades()[0]["trade_id"]
    assert restored.paper.cash == pytest.approx(cash)
    assert restored.paper.realized_pnl == pytest.approx(0.0)
    assert len(restored.paper.fills) == 1


def test_restart_with_open_and_closed_trades(tmp_db):
    journal = PaperJournal(tmp_db)
    first = PaperSession(paper=PaperBroker(100_000), journal=journal)
    seed_common_paper_contracts(first.instruments)
    bars = _orb_bars()
    now = _closed_at(bars)
    first.step(
        now=now,
        bars_by_symbol={SYMBOL: bars, "NSE:NIFTY 50": bars},
        prices={SYMBOL: book(103.5, ts=now), "NSE:NIFTY 50": 25728.55},
        report=_report(),
    )
    first.step(
        now=now + timedelta(minutes=5),
        bars_by_symbol={SYMBOL: bars, OTHER: bars, "NSE:NIFTY 50": bars},
        prices={
            SYMBOL: book(120.0, bid=120.0, ask=120.2, ts=now + timedelta(minutes=5)),
            OTHER: book(103.5, ts=now + timedelta(minutes=5)),
            "NSE:NIFTY 50": 25728.55,
        },
        report=_report(),
    )
    assert journal.realized_pnl("2026-12-21") != 0
    assert first.paper.positions()
    cash = first.paper.cash
    pnl = first.paper.realized_pnl
    restored = PaperSession(paper=PaperBroker(100_000), journal=PaperJournal(tmp_db))
    assert restored.paper.realized_pnl == pytest.approx(pnl)
    assert restored.paper.cash == pytest.approx(cash)
    assert {pos.instrument for pos in restored.paper.positions()} == {OTHER}
    assert restored._reconcile_ok is True


def test_entry_costs_are_not_charged_twice_on_restore(tmp_db):
    session, journal = _enter_and_maybe_exit(tmp_db)
    entry = journal.open_trades()[0]["entry"]
    qty = journal.open_trades()[0]["quantity"]
    restored = PaperSession(paper=PaperBroker(100_000), journal=PaperJournal(tmp_db))
    assert restored.paper.cash == pytest.approx(100_000 - float(entry) * int(qty))
    assert restored.paper.fills[0].price == pytest.approx(float(entry))
    assert restored.paper.positions()[0].average_price == pytest.approx(float(entry))


def test_closed_trade_pnl_is_not_counted_twice(tmp_db):
    session, journal = _enter_and_maybe_exit(tmp_db, exit_bid=120.0)
    pnl = journal.realized_pnl()
    restored = PaperSession(paper=PaperBroker(100_000), journal=PaperJournal(tmp_db))
    again = PaperSession(paper=PaperBroker(100_000), journal=PaperJournal(tmp_db))
    assert restored.paper.realized_pnl == pytest.approx(pnl)
    assert again.paper.realized_pnl == pytest.approx(pnl)
    assert restored.journal.realized_pnl() == pytest.approx(pnl)


def test_cash_and_journal_reconcile_after_restart(tmp_db):
    session, journal = _enter_and_maybe_exit(tmp_db, exit_bid=90.0)
    restored = PaperSession(paper=PaperBroker(100_000), journal=PaperJournal(tmp_db))
    expected_cash = 100_000 + journal.realized_pnl()
    assert restored.paper.cash == pytest.approx(expected_cash)
    assert restored.paper.realized_pnl == pytest.approx(journal.realized_pnl())
    assert restored.snapshot()["cash"] == pytest.approx(round(expected_cash, 2))
    assert restored._reconcile_ok is True


def test_unrealized_loss_contributes_to_daily_loss(tmp_db):
    journal = PaperJournal(tmp_db)
    journal.open_trade(_open_row("open-loss", SYMBOL, entry=100.0, stop=10.0, target=200.0))
    session = PaperSession(paper=PaperBroker(100_000), journal=journal)
    seed_common_paper_contracts(session.instruments)
    bars = _orb_bars()
    now = datetime(2026, 12, 21, 10, 0, tzinfo=IST)
    snap = session.step(
        now=now,
        bars_by_symbol={SYMBOL: bars, OTHER: bars, "NSE:NIFTY 50": bars},
        prices={
            SYMBOL: book(50.0, bid=50.0, ask=50.2, ts=now),
            OTHER: book(103.5, ts=now),
            "NSE:NIFTY 50": 25728.55,
        },
        report=_report(),
    )
    assert session.paper.positions()
    assert snap["unrealized_pnl"] < -3000
    assert snap["trades_today"] == 1
    decision = session.risk.evaluate(
        _proposal(instrument=OTHER),
        session._risk_state("2026-12-21"),
        regime=classify_regime("2026-12-21", 0.8),
        last_price=apply_slippage(103.5, "BUY"),
        option_lot=65,
        now=now,
    )
    assert decision.action == "reject"
    assert any("daily loss" in reason for reason in decision.reasons)


def test_missing_quote_produces_incomplete_risk_state(tmp_db):
    journal = PaperJournal(tmp_db)
    journal.open_trade(_open_row("open-miss", SYMBOL))
    session = PaperSession(paper=PaperBroker(100_000), journal=journal)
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
    assert snap["unrealized_pnl"] is None
    assert session.paper.positions()
    state = session._risk_state("2026-12-21")
    assert state.incomplete is True
    decision = session.risk.evaluate(
        _proposal(instrument=OTHER),
        state,
        last_price=apply_slippage(103.5, "BUY"),
        option_lot=65,
        now=datetime(2026, 12, 21, 10, 0, tzinfo=IST),
    )
    assert decision.action == "reject"
    assert any("incomplete" in reason for reason in decision.reasons)


def test_daily_loss_limit_blocks_new_entries(tmp_db):
    journal = PaperJournal(tmp_db)
    row = _open_row("closed-loss", SYMBOL, entry=100.0)
    journal.open_trade(row)
    exit_price = apply_slippage(50.0, "SELL")
    pnl, _ = closed_trade_pnl({**row, "exit_price": exit_price, "status": "closed"})
    journal.close_trade("closed-loss", exit_price, pnl, "stop")
    journal.open_trade(_open_row("still-open", OTHER, entry=100.0, stop=10.0, target=200.0))
    session = PaperSession(paper=PaperBroker(100_000), journal=journal)
    seed_common_paper_contracts(session.instruments)
    bars = _orb_bars()
    snap = session.step(
        now=datetime(2026, 12, 21, 10, 0, tzinfo=IST),
        bars_by_symbol={OTHER: bars, "NFO:BANKNIFTY26DEC52000CE": bars, "NSE:NIFTY 50": bars, "NSE:NIFTY BANK": bars},
        prices={
            OTHER: book(90.0, bid=90.0, ask=90.2, ts=datetime(2026, 12, 21, 10, 0, tzinfo=IST)),
            "NFO:BANKNIFTY26DEC52000CE": book(103.5, ts=datetime(2026, 12, 21, 10, 0, tzinfo=IST)),
            "NSE:NIFTY 50": 25728.55,
            "NSE:NIFTY BANK": 52040.0,
        },
        report=_report(),
    )
    assert snap["pnl_today"] <= -3000 or (snap["net_daily_pnl"] or 0) <= -3000
    assert OTHER in {pos.instrument for pos in session.paper.positions()}
    assert snap["trades_today"] == 2


def test_existing_positions_continue_after_entry_halt(tmp_db):
    journal = PaperJournal(tmp_db)
    journal.open_trade(_open_row("halt-open", SYMBOL, entry=100.0, stop=40.0, target=200.0))
    session = PaperSession(paper=PaperBroker(100_000), journal=journal)
    seed_common_paper_contracts(session.instruments)
    bars = _orb_bars()
    halt = session.step(
        now=datetime(2026, 12, 21, 10, 0, tzinfo=IST),
        bars_by_symbol={SYMBOL: bars, OTHER: bars, "NSE:NIFTY 50": bars},
        prices={SYMBOL: book(50.0, bid=50.0, ask=50.2, ts=datetime(2026, 12, 21, 10, 0, tzinfo=IST)), OTHER: book(103.5, ts=datetime(2026, 12, 21, 10, 0, tzinfo=IST)), "NSE:NIFTY 50": 25728.55},
        report=_report(),
    )
    assert halt["trades_today"] == 1
    assert session.paper.positions()
    session.step(
        now=datetime(2026, 12, 21, 10, 5, tzinfo=IST),
        bars_by_symbol={SYMBOL: bars, "NSE:NIFTY 50": bars},
        prices={SYMBOL: book(39.0, bid=39.0, ask=39.2), "NSE:NIFTY 50": 25728.55},
        report=_report(),
    )
    assert session.paper.positions() == []
    closed = journal.trades_on("2026-12-21")[0]
    assert closed["status"] == "closed"
    assert closed["exit_reason"] == "stop"


def test_peak_equity_survives_restart(tmp_db):
    session, journal = _enter_and_maybe_exit(tmp_db, exit_bid=120.0)
    peak = session._peak_equity
    assert peak > 100_000
    restored = PaperSession(paper=PaperBroker(100_000), journal=PaperJournal(tmp_db))
    assert restored._peak_equity == pytest.approx(peak)
    assert restored.snapshot()["peak_equity"] == pytest.approx(round(peak, 2))


def test_drawdown_is_measured_from_actual_peak(tmp_db):
    session, journal = _enter_and_maybe_exit(tmp_db, exit_bid=120.0)
    peak = session._peak_equity
    journal.open_trade(_open_row("dd-open", OTHER, entry=100.0, stop=10.0, target=200.0))
    restarted = PaperSession(paper=PaperBroker(100_000), journal=PaperJournal(tmp_db))
    bars = _orb_bars()
    snap = restarted.step(
        now=datetime(2026, 12, 21, 11, 0, tzinfo=IST),
        bars_by_symbol={OTHER: bars, "NSE:NIFTY 50": bars},
        prices={OTHER: book(80.0, bid=80.0, ask=80.2), "NSE:NIFTY 50": 25728.55},
        report=_report(),
    )
    assert snap["peak_equity"] == pytest.approx(round(peak, 2))
    assert snap["equity"] < peak
    expected = (peak - snap["equity"]) / peak * 100.0
    assert snap["drawdown_pct"] == pytest.approx(expected, rel=1e-3)
    assert snap["peak_equity"] != 100_000


def test_size_factor_reduces_option_size_when_applicable():
    engine = RiskEngine()
    proposal = _proposal(entry_price=100, stop_loss=95, target=110)
    fill = apply_slippage(100, "BUY")
    mixed = classify_regime("2026-12-21", 0.0)
    assert mixed.size_factor == 0.5
    decision = engine.evaluate(
        proposal,
        RiskState(capital=100_000, cash=100_000, peak_equity=100_000),
        regime=mixed,
        last_price=fill,
        option_lot=65,
        now=datetime(2026, 12, 21, 10, 0, tzinfo=IST),
    )
    assert fill * 65 < 12_000
    assert fill * 65 > 6_000
    assert decision.action == "reject"
    assert any("size-factor" in reason or "budget" in reason for reason in decision.reasons)


def test_aggregate_open_risk_limit_is_enforced_for_options():
    engine = RiskEngine()
    state = RiskState(
        capital=100_000,
        cash=80_000,
        peak_equity=100_000,
        open_positions=[
            OpenRisk(SYMBOL, "index_option", "BUY", 65, 800.0, 6500.0),
            OpenRisk(OTHER, "index_option", "BUY", 65, 650.0, 6500.0),
        ],
    )
    decision = engine.evaluate(
        _proposal(instrument="NFO:BANKNIFTY26DEC52000CE", entry_price=100, stop_loss=95, target=110),
        state,
        regime=classify_regime("2026-12-21", 0.8),
        last_price=100,
        option_lot=30,
        now=datetime(2026, 12, 21, 10, 0, tzinfo=IST),
    )
    assert decision.action == "reject"
    assert any("aggregate open risk" in reason for reason in decision.reasons)


def test_one_lot_exceeding_risk_limit_is_rejected():
    engine = RiskEngine()
    decision = engine.evaluate(
        _proposal(entry_price=100, stop_loss=70, target=110),
        RiskState(capital=100_000, cash=100_000, peak_equity=100_000),
        regime=classify_regime("2026-12-21", 0.8),
        last_price=100,
        option_lot=65,
        now=datetime(2026, 12, 21, 10, 0, tzinfo=IST),
    )
    assert 30 * 65 > 1500
    assert decision.action == "reject"
    assert any("risk" in reason for reason in decision.reasons)
