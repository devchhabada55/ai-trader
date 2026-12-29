from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from trader.execution.paper import PaperBroker
from trader.paper.journal import PaperJournal
from trader.paper.session import PaperSession
from trader.strategy.cross_section import CrossSectionEngine
from trader.strategy.regime import classify_regime
from trader.strategy.setups import Bar

IST = ZoneInfo("Asia/Kolkata")


def _series(start_px: float, drift: float, volume: float, last_volume: float | None = None) -> list[Bar]:
    start = datetime(2026, 12, 21, 9, 15, tzinfo=IST)
    bars = []
    px = start_px
    for i in range(8):
        o = px
        c = px + drift
        h = max(o, c) + 0.4
        l = min(o, c) - 0.4
        vol = last_volume if last_volume is not None and i == 7 else volume
        bars.append(Bar(start + timedelta(minutes=5 * i), o, h, l, c, vol))
        px = c
    return bars


def _universe():
    return {
        "NSE:NIFTY 50": _series(25000, 2.0, 100000),
        "NSE:INFY": _series(1100, 4.0, 10000, last_volume=18000),
        "NSE:TCS": _series(2500, 0.4, 8000),
        "NSE:ITC": _series(300, 0.1, 9000),
        "NSE:SBIN": _series(1100, -0.2, 9000),
        "NSE:LT": _series(4300, 0.3, 7000),
    }


def test_residual_momentum_picks_leader_vs_nifty():
    engine = CrossSectionEngine()
    now = datetime(2026, 12, 21, 10, 0, tzinfo=IST)
    regime = classify_regime("2026-12-21", 0.8)
    proposals = engine.evaluate(_universe(), regime, now=now)
    momentum = [p for p in proposals if p.setup == "residual_momentum"]
    assert momentum
    assert momentum[0].instrument == "NSE:INFY"
    assert momentum[0].side == "BUY"
    assert momentum[0].confidence >= 0.52


def test_residual_reversion_fades_stretch_on_mixed_day():
    engine = CrossSectionEngine()
    now = datetime(2026, 12, 21, 11, 0, tzinfo=IST)
    bars = {
        "NSE:NIFTY 50": _series(25000, 0.5, 100000),
        "NSE:INFY": _series(1100, 3.5, 10000, last_volume=9000),
        "NSE:TCS": _series(2500, 0.2, 8000),
        "NSE:ITC": _series(300, 0.1, 9000),
        "NSE:SBIN": _series(1100, -0.1, 9000),
        "NSE:LT": _series(4300, 0.2, 7000),
    }
    regime = classify_regime("2026-12-21", 0.1)
    proposals = engine.evaluate(bars, regime, now=now)
    fades = [p for p in proposals if p.setup == "residual_reversion" and p.instrument == "NSE:INFY"]
    assert fades
    assert fades[0].side == "SELL"


def test_residual_scan_ignores_nfo_option_bars():
    engine = CrossSectionEngine()
    now = datetime(2026, 12, 21, 10, 0, tzinfo=IST)
    bars = _universe()
    bars["NFO:NIFTY26D2225750CE"] = _series(1100, 4.0, 10000, last_volume=18000)
    proposals = engine.evaluate(bars, classify_regime("2026-12-21", 0.8), now=now)
    assert proposals
    assert all(item.instrument.startswith("NSE:") for item in proposals)
    assert all(item.book == "cash_mis" for item in proposals)


def test_paper_session_can_take_residual_momentum(tmp_db):
    journal = PaperJournal(tmp_db)
    session = PaperSession(paper=PaperBroker(100_000), journal=journal)
    bars = _universe()
    now = datetime(2026, 12, 21, 10, 0, tzinfo=IST)
    report = {
        "trade_date": "2026-12-21",
        "watchlist": {
            "items": [{"instrument": symbol, "excluded": False} for symbol in bars]
        },
        "regime": classify_regime("2026-12-21", 0.8).model_dump(),
        "event_cards": [],
        "sources": ["test"],
    }
    prices = {symbol: rows[-1].close for symbol, rows in bars.items()}
    snap = session.step(now=now, bars_by_symbol=bars, prices=prices, report=report)
    assert snap["trades_today"] == 0
    assert session.paper.positions() == []
