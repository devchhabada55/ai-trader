from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from trader.agents.chart import ChartAnalyst, side_allowed
from trader.data.instruments import InstrumentStore
from trader.execution.paper import PaperBroker
from trader.paper.journal import PaperJournal
from trader.paper.session import PaperSession
from trader.strategy.futures import futures_vwap_bars, near_month_future
from trader.strategy.mtf import analyse_chart, resample
from trader.strategy.regime import classify_regime
from trader.strategy.setups import Bar, vwap
from tests.fakes import book, seed_common_paper_contracts

IST = ZoneInfo("Asia/Kolkata")


def _trend_bars(up: bool = True, end_hour: int = 11, end_minute: int = 35) -> list[Bar]:
    start = datetime(2026, 12, 21, 9, 15, tzinfo=IST)
    end = datetime(2026, 12, 21, end_hour, end_minute, tzinfo=IST)
    bars = []
    px = 100.0
    ts = start
    step = 0.35 if up else -0.35
    while ts <= end:
        close = px + step
        high = max(px, close) + 0.15
        low = min(px, close) - 0.15
        volume = 18000 if ts == end else 10000
        bars.append(Bar(ts, px, high, low, close, volume))
        px = close
        ts += timedelta(minutes=5)
    return bars


def test_resample_builds_10_and_15_minute_bars():
    bars = _trend_bars()
    ten = resample(bars, 10)
    fifteen = resample(bars, 15)
    assert ten
    assert fifteen
    assert ten[0].ts.minute in {15, 25, 35, 45, 55, 5}
    assert fifteen[0].open == bars[0].open
    assert fifteen[-1].close == bars[-1].close


def test_mtf_uptrend_prefers_ce_and_downtrend_prefers_pe():
    up = analyse_chart(_trend_bars(up=True))
    down = analyse_chart(_trend_bars(up=False))
    assert up["prefer"] == "CE"
    assert down["prefer"] == "PE"


def test_afternoon_plan_keeps_both_sides_open():
    plan = ChartAnalyst().plan(_trend_bars(up=True), _trend_bars(up=False))
    assert plan["nifty"]["prefer"] == "CE"
    assert plan["banknifty"]["prefer"] == "PE"
    assert side_allowed(plan, "NFO:NIFTY26D2225750CE") is True
    assert side_allowed(plan, "NFO:NIFTY26D2225750PE") is True
    assert side_allowed(plan, "NFO:BANKNIFTY26DEC52000PE") is True
    assert side_allowed(plan, "NFO:BANKNIFTY26DEC52000CE") is True


def _report(change=0.0):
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


def _seed_futures(store: InstrumentStore) -> None:
    store.replace_all(
        [
            {
                "instrument_token": 501,
                "exchange": "NFO",
                "tradingsymbol": "NIFTY26DECFUT",
                "name": "NIFTY",
                "instrument_type": "FUT",
                "segment": "NFO-FUT",
                "lot_size": 65,
                "expiry": "2026-12-31",
            },
            {
                "instrument_token": 502,
                "exchange": "NFO",
                "tradingsymbol": "NIFTY27JANFUT",
                "name": "NIFTY",
                "instrument_type": "FUT",
                "segment": "NFO-FUT",
                "lot_size": 65,
                "expiry": "2027-01-28",
            },
            {
                "instrument_token": 601,
                "exchange": "NFO",
                "tradingsymbol": "BANKNIFTY26DECFUT",
                "name": "BANKNIFTY",
                "instrument_type": "FUT",
                "segment": "NFO-FUT",
                "lot_size": 30,
                "expiry": "2026-12-31",
            },
            {
                "instrument_token": 602,
                "exchange": "NFO",
                "tradingsymbol": "BANKNIFTY27JANFUT",
                "name": "BANKNIFTY",
                "instrument_type": "FUT",
                "segment": "NFO-FUT",
                "lot_size": 30,
                "expiry": "2027-01-28",
            },
        ]
    )


def _index_bars_away_from_futures(up: bool = True) -> list[Bar]:
    bars = _trend_bars(up=up)
    shifted = []
    for bar in bars:
        shifted.append(
            Bar(bar.ts, bar.open + 24900, bar.high + 24900, bar.low + 24900, bar.close + 24900, 0)
        )
    return shifted


def test_afternoon_vwap_uses_futures_price_not_index():
    index_bars = _index_bars_away_from_futures(up=True)
    futures_bars = _trend_bars(up=True)
    view = analyse_chart(index_bars, vwap_bars=futures_bars, vwap_available=True)
    fut_vwap = vwap(futures_bars)
    assert fut_vwap is not None
    five = view["timeframes"]["5minute"]
    assert five["vwap_available"] is True
    assert five["vwap"] == round(fut_vwap, 2)
    assert five["vwap_price"] == round(futures_bars[-1].close, 2)
    assert five["vwap_price"] != round(index_bars[-1].close, 2)
    assert five["last"] == round(index_bars[-1].close, 2)
    assert five["vwap"] < 200
    assert index_bars[-1].close > 24000


def test_near_month_futures_roll_after_expiry(tmp_db):
    store = InstrumentStore(tmp_db)
    _seed_futures(store)
    december = near_month_future(store.nifty_futures(), date(2026, 12, 31))
    january = near_month_future(store.nifty_futures(), date(2027, 1, 1))
    bank_january = near_month_future(store.banknifty_futures(), date(2027, 1, 1))
    assert december["tradingsymbol"] == "NIFTY26DECFUT"
    assert january["tradingsymbol"] == "NIFTY27JANFUT"
    assert bank_january["tradingsymbol"] == "BANKNIFTY27JANFUT"


def test_missing_or_stale_futures_marks_vwap_unavailable(caplog):
    bars = _trend_bars(up=True)
    now = bars[-1].ts
    missing, reason = futures_vwap_bars([], now)
    assert missing is None
    assert reason == "missing"
    stale_bars = [
        Bar(bar.ts - timedelta(minutes=30), bar.open, bar.high, bar.low, bar.close, bar.volume)
        for bar in bars
    ]
    stale, stale_reason = futures_vwap_bars(stale_bars, now)
    assert stale is None
    assert stale_reason == "stale"
    view = analyse_chart(bars, vwap_bars=None, vwap_available=False)
    assert view["timeframes"]["5minute"]["vwap"] is None
    assert view["timeframes"]["5minute"]["vwap_available"] is False
    plan = ChartAnalyst().plan(
        bars,
        bars,
        nifty_vwap_bars=None,
        bank_vwap_bars=None,
        nifty_vwap_available=False,
        bank_vwap_available=False,
    )
    assert plan["nifty"]["timeframes"]["5minute"]["vwap"] is None


def test_afternoon_session_marks_vwap_unavailable_without_futures(tmp_db, caplog):
    journal = PaperJournal(tmp_db)
    session = PaperSession(paper=PaperBroker(100_000), journal=journal)
    seed_common_paper_contracts(session.instruments)
    bars = _trend_bars(up=True)
    now = bars[-1].ts + timedelta(minutes=5)
    symbol = "NFO:NIFTY26D2225750CE"
    with caplog.at_level("WARNING"):
        snap = session.step(
            now=now,
            bars_by_symbol={symbol: bars, "NSE:NIFTY 50": bars, "NSE:NIFTY BANK": bars},
            prices={symbol: book(bars[-1].close, ts=now), "NSE:NIFTY 50": 25728.55, "NSE:NIFTY BANK": 52040.0},
            report=_report(0.0),
        )
    five = snap["afternoon_plan"]["nifty"]["timeframes"]["5minute"]
    assert five["vwap"] is None
    assert five["vwap_available"] is False
    assert "Futures VWAP unavailable" in caplog.text


def test_afternoon_session_takes_ce_when_mtf_is_bullish(tmp_db):
    journal = PaperJournal(tmp_db)
    session = PaperSession(paper=PaperBroker(100_000), journal=journal)
    _seed_futures(session.instruments)
    seed_common_paper_contracts(session.instruments)
    bars = _trend_bars(up=True)
    option_bars = [
        Bar(bar.ts, bar.open - 20, bar.high - 20, bar.low - 20, bar.close - 20, bar.volume)
        for bar in bars
    ]
    now = bars[-1].ts + timedelta(minutes=5)
    symbol = "NFO:NIFTY26D2225750CE"
    snap = session.step(
        now=now,
        bars_by_symbol={
            symbol: option_bars,
            "NSE:NIFTY 50": bars,
            "NSE:NIFTY BANK": bars,
            "NFO:NIFTY26DECFUT": bars,
            "NFO:BANKNIFTY26DECFUT": bars,
        },
        prices={symbol: book(option_bars[-1].close, ts=now), "NSE:NIFTY 50": 25728.55, "NSE:NIFTY BANK": 52040.0},
        report=_report(0.0),
    )
    assert snap["afternoon_plan"]["nifty"]["prefer"] == "CE"
    assert snap["afternoon_plan"]["nifty_futures"] == "NFO:NIFTY26DECFUT"
    assert snap["afternoon_plan"]["nifty"]["timeframes"]["5minute"]["vwap_available"] is True
    assert snap["trades_today"] == 1
    assert session.paper.positions()[0].instrument == symbol
    assert all("FUT" not in pos.instrument for pos in session.paper.positions())


def test_afternoon_session_does_not_buy_pe_on_bullish_index_chart(tmp_db):
    session = PaperSession(paper=PaperBroker(100_000), journal=PaperJournal(tmp_db))
    _seed_futures(session.instruments)
    seed_common_paper_contracts(session.instruments)
    bars = _trend_bars(up=True)
    now = bars[-1].ts + timedelta(minutes=5)
    symbol = "NFO:NIFTY26D2225750PE"
    snap = session.step(
        now=now,
        bars_by_symbol={
            symbol: bars,
            "NSE:NIFTY 50": bars,
            "NSE:NIFTY BANK": bars,
            "NFO:NIFTY26DECFUT": bars,
            "NFO:BANKNIFTY26DECFUT": bars,
        },
        prices={symbol: book(bars[-1].close, ts=now), "NSE:NIFTY 50": 25728.55, "NSE:NIFTY BANK": 52040.0},
        report=_report(0.0),
    )
    assert snap["afternoon_plan"]["nifty"]["prefer"] == "CE"
    assert snap["trades_today"] == 0
    assert session.paper.positions() == []
