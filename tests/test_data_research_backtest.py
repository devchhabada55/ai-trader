from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from trader.agents.pipeline import ResearchPipeline
from trader.backtest.engine import BacktestEngine
from trader.backtest.walkforward import walk_forward
from trader.data.calendar import TradingCalendar
from trader.data.candles import CandleLoader
from trader.data.instruments import InstrumentStore
from trader.data.news import NewsIngestor
from trader.strategy.setups import Bar
from tests.fakes import FakeKite

IST = ZoneInfo("Asia/Kolkata")


def _bars(n=20, start_price=1500.0):
    start = datetime(2026, 12, 21, 9, 30, tzinfo=IST)
    bars = []
    price = start_price
    for i in range(n):
        ts = start + timedelta(minutes=5 * i)
        bars.append(Bar(ts, price, price + 5, price - 2, price + 1, 10000 + i * 500))
        price += 1.5
    return bars


def test_calendar_weekend():
    cal = TradingCalendar()
    assert cal.is_trading_day(datetime(2026, 12, 21).date()) is True
    assert cal.is_trading_day(datetime(2026, 12, 20).date()) is False


def test_instrument_store(tmp_db):
    store = InstrumentStore(tmp_db)
    store.replace_all(FakeKite().instruments())
    assert store.token_for("NSE:INFY") == 408065
    assert store.nifty_options()


def test_candle_loader_roundtrip(tmp_db):
    loader = CandleLoader(path=tmp_db, sleeper=lambda _s: None)
    fake = FakeKite()
    loader.historical_fn = fake.historical_data
    n = loader.fetch_and_store("NSE:INFY", 408065, "5minute", lookback_days=1)
    assert n > 0
    rows = loader.load_range(
        "NSE:INFY",
        "5minute",
        datetime(2026, 12, 21, 9, 0, tzinfo=IST),
        datetime(2026, 12, 21, 16, 0, tzinfo=IST),
    )
    assert rows


def test_news_dedupe(tmp_db):
    ingest = NewsIngestor(tmp_db)
    entries = [{"title": "INFY wins order", "link": "http://x", "summary": "deal"}]
    assert ingest.ingest_entries("test", entries) == 1
    assert ingest.ingest_entries("test", entries) == 0


def test_l0_report_has_sources(tmp_db):
    report = ResearchPipeline(tmp_db).run("2026-12-21", nifty_change_pct=0.2)
    assert report["sources"]
    assert report["regime"]["regime"] in {"mixed", "strong_bull", "strong_bear", "high_event"}
    assert "No orders" in report["notes"]


def test_backtest_and_walkforward_run():
    engine = BacktestEngine()
    day = _bars()
    result = engine.run_day("NSE:INFY", day, nifty_change_pct=0.7)
    assert result.summary()["cash_flat_pnl"] == 0.0
    wf = walk_forward("NSE:INFY", [day] * 16, train_days=10, test_days=5)
    assert "setups_enabled" in wf
    assert wf["reason"]
