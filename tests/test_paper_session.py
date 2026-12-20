from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from trader.execution.paper import PaperBroker
from trader.paper.journal import PaperJournal
from trader.paper.quality import evaluate_quality, reward_risk
from trader.paper.session import PaperSession
from trader.risk.engine import RiskEngine, RiskState
from trader.schemas.proposal import TradeProposal
from trader.strategy.regime import classify_regime
from trader.strategy.setups import Bar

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
    start = datetime(2026, 12, 21, 9, 30, tzinfo=IST)
    bars = []
    for i in range(3):
        bars.append(Bar(start + timedelta(minutes=5 * i), 100, 102, 99.5, 101, 10000))
    bars.append(Bar(start + timedelta(minutes=15), 101, 101.4, 100.8, 101.1, 9000))
    bars.append(Bar(start + timedelta(minutes=20), 101.2, 104, 101.0, 103.5, 25000))
    return bars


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
    bars = _orb_bars()
    now = bars[-1].ts
    snap = session.step(
        now=now,
        bars_by_symbol={"NSE:INFY": bars},
        prices={"NSE:INFY": 103.5},
        report=_report(),
    )
    assert snap["trades_today"] == 1
    assert session.paper.positions()
    target = session.paper.positions()[0].target
    snap = session.step(
        now=now + timedelta(minutes=5),
        bars_by_symbol={"NSE:INFY": bars},
        prices={"NSE:INFY": float(target) + 0.1},
        report=_report(),
    )
    assert session.paper.positions() == []
    closed = journal.trades_on("2026-12-21")[0]
    assert closed["status"] == "closed"
    assert closed["exit_reason"] == "target"
    assert closed["pnl"] is not None


def _option_report():
    return {
        "trade_date": "2026-12-21",
        "watchlist": {"items": [{"instrument": "NSE:NIFTY 50", "excluded": False}]},
        "regime": classify_regime("2026-12-21", 0.8).model_dump(),
        "event_cards": [],
        "sources": ["test"],
    }


def test_paper_session_can_buy_nifty_ce(tmp_db):
    journal = PaperJournal(tmp_db)
    session = PaperSession(paper=PaperBroker(100_000), journal=journal)
    bars = _orb_bars()
    now = bars[-1].ts
    symbol = "NFO:NIFTY26D2225750CE"
    snap = session.step(
        now=now,
        bars_by_symbol={symbol: bars, "NSE:NIFTY 50": bars},
        prices={symbol: 103.5, "NSE:NIFTY 50": 25728.55},
        report=_option_report(),
    )
    assert snap["trades_today"] == 1
    pos = session.paper.positions()[0]
    assert pos.instrument == symbol
    assert pos.book == "index_option"
    assert pos.quantity == 65
    snap = session.step(
        now=datetime(2026, 12, 21, 15, 12, tzinfo=IST),
        bars_by_symbol={symbol: bars, "NSE:NIFTY 50": bars},
        prices={symbol: 103.5, "NSE:NIFTY 50": 25728.55},
        report=_option_report(),
    )
    assert session.paper.positions()
    snap = session.step(
        now=datetime(2026, 12, 21, 15, 15, tzinfo=IST),
        bars_by_symbol={symbol: bars, "NSE:NIFTY 50": bars},
        prices={symbol: 104.0, "NSE:NIFTY 50": 25728.55},
        report=_option_report(),
    )
    assert session.paper.positions() == []
    closed = journal.trades_on("2026-12-21")[0]
    assert closed["exit_reason"] == "flatten"


def test_paper_session_blocks_pe_in_strong_bull(tmp_db):
    session = PaperSession(paper=PaperBroker(100_000), journal=PaperJournal(tmp_db))
    bars = _orb_bars()
    symbol = "NFO:NIFTY26D2225750PE"
    snap = session.step(
        now=bars[-1].ts,
        bars_by_symbol={symbol: bars, "NSE:NIFTY 50": bars},
        prices={symbol: 103.5, "NSE:NIFTY 50": 25728.55},
        report=_option_report(),
    )
    assert snap["trades_today"] == 0
    assert session.paper.positions() == []


def test_paper_does_not_force_five_trades(tmp_db):
    session = PaperSession(paper=PaperBroker(100_000), journal=PaperJournal(tmp_db))
    now = datetime(2026, 12, 21, 11, 0, tzinfo=IST)
    flat = [
        Bar(now - timedelta(minutes=5 * i), 100, 100.2, 99.8, 100, 8000)
        for i in range(8, 0, -1)
    ]
    snap = session.step(
        now=now,
        bars_by_symbol={"NSE:INFY": flat},
        prices={"NSE:INFY": 100},
        report=_report(),
    )
    assert snap["trades_today"] == 0
    assert snap["status"] == "no_quality_setup"
