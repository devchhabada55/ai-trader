from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from trader.backtest.costs import apply_slippage
from trader.execution.paper import PaperBroker
from trader.paper.journal import PaperJournal
from trader.paper.quality import evaluate_quality, reward_risk
from trader.paper.session import PaperSession
from trader.risk.engine import RiskEngine, RiskState
from trader.schemas.proposal import TradeProposal
from trader.strategy.regime import classify_regime
from trader.strategy.setups import Bar
from tests.fakes import book, seed_common_paper_contracts

IST = ZoneInfo("Asia/Kolkata")


def _report(symbol="NSE:INFY"):
    return {
        "trade_date": "2026-12-21",
        "watchlist": {"items": [{"instrument": symbol, "excluded": False}]},
        "regime": classify_regime("2026-12-21", 0.8).model_dump(),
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


def _orb_down_bars():
    start = datetime(2026, 12, 21, 9, 15, tzinfo=IST)
    bars = []
    for i in range(3):
        bars.append(Bar(start + timedelta(minutes=5 * i), 100, 100.5, 98, 99, 10000))
    bars.append(Bar(start + timedelta(minutes=15), 99, 99.2, 98.6, 98.9, 9000))
    bars.append(Bar(start + timedelta(minutes=20), 98.8, 99.0, 96.0, 96.5, 25000))
    return bars


def _closed_at(bars):
    return bars[-1].ts + timedelta(minutes=5)


def test_weekly_halt_disabled_for_paper():
    engine = RiskEngine()
    state = RiskState(
        capital=100_000,
        cash=100_000,
        realized_pnl_week=-10_000,
        peak_equity=100_000,
    )
    now = datetime(2026, 12, 21, 10, 0, tzinfo=IST)
    proposal = TradeProposal(
        instrument="NSE:INFY",
        book="cash_mis",
        side="BUY",
        entry_price=1500,
        stop_loss=1490,
        target=1515,
        thesis="ORB long with volume",
        evidence=["bars:NSE:INFY", "setup:opening_range_breakout"],
        invalidation="close back below OR high",
        confidence=0.55,
        setup="opening_range_breakout",
        created_at=now,
        expires_at=now + timedelta(seconds=60),
    )
    decision = engine.evaluate(
        proposal,
        state,
        regime=classify_regime("2026-12-21", 0.8),
        last_price=1500,
        now=now,
    )
    assert decision.action != "reject" or "weekly" not in " ".join(decision.reasons)


def test_daily_trade_cap():
    engine = RiskEngine()
    state = RiskState(capital=100_000, cash=100_000, peak_equity=100_000, trades_today=5)
    now = datetime(2026, 12, 21, 10, 0, tzinfo=IST)
    proposal = TradeProposal(
        instrument="NSE:INFY",
        book="cash_mis",
        side="BUY",
        entry_price=1500,
        stop_loss=1490,
        target=1515,
        thesis="ORB long with volume",
        evidence=["bars:NSE:INFY", "setup:opening_range_breakout"],
        invalidation="close back below OR high",
        confidence=0.55,
        setup="opening_range_breakout",
        created_at=now,
        expires_at=now + timedelta(seconds=60),
    )
    decision = engine.evaluate(proposal, state, last_price=1500, now=now)
    assert decision.action == "reject"
    assert any("cap" in r for r in decision.reasons)


def test_quality_skips_off_watchlist():
    now = datetime(2026, 12, 21, 10, 0, tzinfo=IST)
    proposal = TradeProposal(
        instrument="NSE:INFY",
        book="cash_mis",
        side="BUY",
        entry_price=100,
        stop_loss=98,
        target=103,
        thesis="ORB long",
        evidence=["bars", "setup"],
        invalidation="lose OR",
        confidence=0.55,
        setup="opening_range_breakout",
        created_at=now,
        expires_at=now + timedelta(seconds=60),
    )
    ok, reasons, _ = evaluate_quality(proposal, _report("NSE:TCS"), _orb_bars(), first_trade=True)
    assert ok is False
    assert any("watchlist" in r for r in reasons)
    assert reward_risk(proposal) >= 1.5


def test_paper_session_enters_and_exits_on_target(tmp_db):
    journal = PaperJournal(tmp_db)
    session = PaperSession(paper=PaperBroker(100_000), journal=journal)
    seed_common_paper_contracts(session.instruments)
    bars = _orb_bars()
    now = _closed_at(bars)
    symbol = "NFO:NIFTY26D2225750CE"
    snap = session.step(
        now=now,
        bars_by_symbol={symbol: bars, "NSE:NIFTY 50": bars},
        prices={symbol: book(103.5, ts=now), "NSE:NIFTY 50": 25728.55},
        report=_option_report(),
    )
    assert snap["trades_today"] == 1
    pos = session.paper.positions()[0]
    fill = apply_slippage(103.5, "BUY")
    assert pos.average_price == pytest.approx(fill)
    assert pos.stop_loss == round(fill * 0.95, 2)
    assert pos.target == round(fill * 1.10, 2)
    snap = session.step(
        now=now + timedelta(minutes=5),
        bars_by_symbol={symbol: bars, "NSE:NIFTY 50": bars},
        prices={symbol: book(float(pos.target) + 0.1, ts=now + timedelta(minutes=5)), "NSE:NIFTY 50": 25728.55},
        report=_option_report(),
    )
    assert session.paper.positions() == []
    closed = journal.trades_on("2026-12-21")[0]
    assert closed["status"] == "closed"
    assert closed["exit_reason"] == "target"
    assert closed["exit_price"] == pytest.approx(apply_slippage(float(pos.target), "SELL"))
    assert closed["pnl"] == pytest.approx(session.paper.realized_pnl)


def _option_report(change=0.8):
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


def test_paper_session_can_buy_nifty_ce(tmp_db):
    journal = PaperJournal(tmp_db)
    session = PaperSession(paper=PaperBroker(100_000), journal=journal)
    seed_common_paper_contracts(session.instruments)
    bars = _orb_bars()
    now = _closed_at(bars)
    symbol = "NFO:NIFTY26D2225750CE"
    snap = session.step(
        now=now,
        bars_by_symbol={symbol: bars, "NSE:NIFTY 50": bars},
        prices={symbol: book(103.5, ts=now), "NSE:NIFTY 50": 25728.55},
        report=_option_report(),
    )
    assert snap["trades_today"] == 1
    pos = session.paper.positions()[0]
    fill = apply_slippage(103.5, "BUY")
    assert pos.instrument == symbol
    assert pos.book == "index_option"
    assert pos.quantity == 65
    assert pos.stop_loss == round(fill * 0.95, 2)
    assert pos.target == round(fill * 1.10, 2)
    snap = session.step(
        now=datetime(2026, 12, 21, 15, 12, tzinfo=IST),
        bars_by_symbol={symbol: bars, "NSE:NIFTY 50": bars},
        prices={symbol: book(103.5, ts=datetime(2026, 12, 21, 15, 12, tzinfo=IST)), "NSE:NIFTY 50": 25728.55},
        report=_option_report(),
    )
    assert session.paper.positions()
    snap = session.step(
        now=datetime(2026, 12, 21, 15, 15, tzinfo=IST),
        bars_by_symbol={symbol: bars, "NSE:NIFTY 50": bars},
        prices={symbol: book(104.0, ts=datetime(2026, 12, 21, 15, 15, tzinfo=IST)), "NSE:NIFTY 50": 25728.55},
        report=_option_report(),
    )
    assert session.paper.positions() == []
    closed = journal.trades_on("2026-12-21")[0]
    assert closed["exit_reason"] == "flatten"


def test_paper_session_blocks_pe_in_strong_bull(tmp_db):
    session = PaperSession(paper=PaperBroker(100_000), journal=PaperJournal(tmp_db))
    seed_common_paper_contracts(session.instruments)
    bars = _orb_bars()
    symbol = "NFO:NIFTY26D2225750PE"
    snap = session.step(
        now=_closed_at(bars),
        bars_by_symbol={symbol: bars, "NSE:NIFTY 50": bars},
        prices={symbol: book(103.5, ts=_closed_at(bars)), "NSE:NIFTY 50": 25728.55},
        report=_option_report(),
    )
    assert snap["trades_today"] == 0
    assert session.paper.positions() == []


def test_paper_does_not_force_five_trades(tmp_db):
    session = PaperSession(paper=PaperBroker(100_000), journal=PaperJournal(tmp_db))
    seed_common_paper_contracts(session.instruments)
    now = datetime(2026, 12, 21, 11, 0, tzinfo=IST)
    flat = [
        Bar(now - timedelta(minutes=5 * i), 100, 100.2, 99.8, 100, 8000)
        for i in range(8, 0, -1)
    ]
    symbol = "NFO:NIFTY26D2225750CE"
    snap = session.step(
        now=now,
        bars_by_symbol={symbol: flat, "NSE:NIFTY 50": flat, "NSE:INFY": _orb_bars()},
        prices={symbol: book(100, ts=now), "NSE:NIFTY 50": 25728.55, "NSE:INFY": 103.5},
        report=_option_report(),
    )
    assert snap["trades_today"] == 0
    assert snap["status"] == "no_quality_setup"


def test_paper_session_can_buy_banknifty_monthly_call(tmp_db):
    journal = PaperJournal(tmp_db)
    session = PaperSession(paper=PaperBroker(100_000), journal=journal)
    seed_common_paper_contracts(session.instruments)
    bars = _orb_bars()
    symbol = "NFO:BANKNIFTY26DEC52000CE"
    snap = session.step(
        now=_closed_at(bars),
        bars_by_symbol={symbol: bars, "NSE:NIFTY BANK": bars, "NSE:NIFTY 50": bars},
        prices={symbol: book(103.5, ts=_closed_at(bars)), "NSE:NIFTY BANK": 52040.0, "NSE:NIFTY 50": 25728.55},
        report=_option_report(),
    )
    assert snap["trades_today"] == 1
    pos = session.paper.positions()[0]
    fill = apply_slippage(103.5, "BUY")
    assert pos.instrument == symbol
    assert pos.quantity == 30
    assert pos.stop_loss == round(fill * 0.95, 2)
    assert pos.target == round(fill * 1.10, 2)


def test_paper_session_can_buy_banknifty_monthly_put(tmp_db):
    journal = PaperJournal(tmp_db)
    session = PaperSession(paper=PaperBroker(100_000), journal=journal)
    seed_common_paper_contracts(session.instruments)
    bars = _orb_bars()
    index_bars = _orb_down_bars()
    symbol = "NFO:BANKNIFTY26DEC52000PE"
    snap = session.step(
        now=_closed_at(index_bars),
        bars_by_symbol={symbol: bars, "NSE:NIFTY BANK": index_bars, "NSE:NIFTY 50": index_bars},
        prices={symbol: book(103.5, ts=_closed_at(index_bars)), "NSE:NIFTY BANK": 52040.0, "NSE:NIFTY 50": 25728.55},
        report=_option_report(change=-0.8),
    )
    assert snap["trades_today"] == 1
    pos = session.paper.positions()[0]
    assert pos.instrument == symbol
    assert pos.quantity == 30


def test_paper_session_opens_three_fno_trades_in_parallel(tmp_db):
    journal = PaperJournal(tmp_db)
    session = PaperSession(paper=PaperBroker(100_000), journal=journal)
    seed_common_paper_contracts(session.instruments)
    start = datetime(2026, 12, 21, 9, 15, tzinfo=IST)
    bars = []
    for i in range(3):
        bars.append(Bar(start + timedelta(minutes=5 * i), 80, 82, 79.5, 81, 10000))
    bars.append(Bar(start + timedelta(minutes=15), 81, 81.4, 80.8, 81.1, 9000))
    bars.append(Bar(start + timedelta(minutes=20), 81.2, 84, 81.0, 83.5, 25000))
    symbols = [
        "NFO:NIFTY26D2225750CE",
        "NFO:NIFTY26D2225750PE",
        "NFO:BANKNIFTY26DEC52000CE",
    ]
    bars_by_symbol = {symbol: bars for symbol in symbols}
    bars_by_symbol["NSE:NIFTY 50"] = bars
    bars_by_symbol["NSE:NIFTY BANK"] = bars
    prices = {symbol: book(83.5, ts=_closed_at(bars)) for symbol in symbols}
    prices["NSE:NIFTY 50"] = 25728.55
    prices["NSE:NIFTY BANK"] = 52040.0
    snap = session.step(
        now=_closed_at(bars),
        bars_by_symbol=bars_by_symbol,
        prices=prices,
        report=_option_report(change=0.0),
    )
    assert snap["trades_today"] == 2
    held = {pos.instrument for pos in session.paper.positions()}
    assert held == {"NFO:NIFTY26D2225750CE", "NFO:BANKNIFTY26DEC52000CE"}
    assert "NFO:NIFTY26D2225750PE" not in held
    assert snap["status"] == "in_trade"


def test_stop_gap_books_bid_and_journal_pnl_matches_broker(tmp_db):
    journal = PaperJournal(tmp_db)
    symbol = "NFO:NIFTY26D2225750CE"
    journal.open_trade(
        {
            "trade_id": "gap-1",
            "trade_date": "2026-12-21",
            "instrument": symbol,
            "side": "BUY",
            "setup": "opening_range_breakout",
            "quantity": 65,
            "entry": 100.0,
            "stop_loss": 95.0,
            "target": 110.0,
            "research": {"thesis": "Restored long CE."},
        }
    )
    paper = PaperBroker(100_000)
    session = PaperSession(paper=paper, journal=journal)
    assert session.paper.fills[-1].price == 100.0
    assert session.paper.positions()[0].average_price == 100.0
    bars = _orb_bars()
    session.step(
        now=datetime(2026, 12, 21, 10, 0, tzinfo=IST),
        bars_by_symbol={symbol: bars, "NSE:NIFTY 50": bars},
        prices={symbol: book(90.0, bid=90.0, ask=90.2), "NSE:NIFTY 50": 25728.55},
        report=_option_report(),
    )
    assert session.paper.positions() == []
    closed = journal.trades_on("2026-12-21")[0]
    expected_exit = apply_slippage(90.0, "SELL")
    assert closed["exit_reason"] == "stop"
    assert closed["exit_price"] == pytest.approx(expected_exit)
    assert closed["exit_price"] < 95.0
    assert closed["pnl"] == pytest.approx(session.paper.realized_pnl)
    assert session.paper.fills[-1].price == pytest.approx(closed["exit_price"])


def test_missing_bid_ask_rejects_entry(tmp_db):
    session = PaperSession(paper=PaperBroker(100_000), journal=PaperJournal(tmp_db))
    seed_common_paper_contracts(session.instruments)
    bars = _orb_bars()
    symbol = "NFO:NIFTY26D2225750CE"
    snap = session.step(
        now=_closed_at(bars),
        bars_by_symbol={symbol: bars, "NSE:NIFTY 50": bars},
        prices={symbol: 103.5, "NSE:NIFTY 50": 25728.55},
        report=_option_report(),
    )
    assert snap["trades_today"] == 0
    assert session.paper.positions() == []


def _open_restored_ce(tmp_db, entry=100.0, stop=95.0, target=110.0):
    journal = PaperJournal(tmp_db)
    symbol = "NFO:NIFTY26D2225750CE"
    journal.open_trade(
        {
            "trade_id": "open-1",
            "trade_date": "2026-12-21",
            "instrument": symbol,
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
    return session, journal, symbol


def test_target_fill_is_capped_at_target_level(tmp_db):
    session, journal, symbol = _open_restored_ce(tmp_db)
    bars = _orb_bars()
    session.step(
        now=datetime(2026, 12, 21, 10, 0, tzinfo=IST),
        bars_by_symbol={symbol: bars, "NSE:NIFTY 50": bars},
        prices={symbol: book(118.0, bid=118.0, ask=118.2), "NSE:NIFTY 50": 25728.55},
        report=_option_report(),
    )
    closed = journal.trades_on("2026-12-21")[0]
    assert closed["exit_reason"] == "target"
    assert closed["exit_price"] == pytest.approx(apply_slippage(110.0, "SELL"))
    assert closed["exit_price"] < apply_slippage(118.0, "SELL")
    assert closed["pnl"] == pytest.approx(session.paper.realized_pnl)


def test_exit_without_bid_uses_last_and_flags_trade(tmp_db):
    session, journal, symbol = _open_restored_ce(tmp_db)
    bars = _orb_bars()
    session.step(
        now=datetime(2026, 12, 21, 10, 0, tzinfo=IST),
        bars_by_symbol={symbol: bars, "NSE:NIFTY 50": bars},
        prices={symbol: {"last": 90.0}, "NSE:NIFTY 50": 25728.55},
        report=_option_report(),
    )
    closed = journal.trades_on("2026-12-21")[0]
    assert closed["exit_reason"] == "stop"
    assert closed["flags"] == "no_bid_ask"
    assert closed["exit_price"] == pytest.approx(apply_slippage(90.0, "SELL"))


def test_missing_bid_and_last_keeps_position_open(tmp_db):
    session, journal, symbol = _open_restored_ce(tmp_db)
    bars = _orb_bars()
    snap = session.step(
        now=datetime(2026, 12, 21, 15, 15, tzinfo=IST),
        bars_by_symbol={symbol: bars, "NSE:NIFTY 50": bars},
        prices={"NSE:NIFTY 50": 25728.55},
        report=_option_report(),
    )
    assert session.paper.positions()
    assert journal.open_trades()
    assert snap["status"] != "flattened"
    assert "No bid or last price" in (snap.get("last_error") or "")
