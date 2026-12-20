from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from trader.data.instruments import InstrumentStore
from trader.paper.quality import evaluate_quality
from trader.schemas.proposal import TradeProposal
from trader.strategy.options import candidate_rows, nearest_expiry, pick_affordable
from trader.strategy.regime import classify_regime
from trader.strategy.setups import Bar

IST = ZoneInfo("Asia/Kolkata")


def _seed(store: InstrumentStore) -> None:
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
                "tick_size": 0.05,
            },
            {
                "instrument_token": 11,
                "exchange": "NFO",
                "tradingsymbol": "NIFTY26D2225750CE",
                "name": "NIFTY",
                "instrument_type": "CE",
                "segment": "NFO-OPT",
                "lot_size": 65,
                "tick_size": 0.05,
                "expiry": "2026-12-22",
                "strike": 25750,
            },
            {
                "instrument_token": 12,
                "exchange": "NFO",
                "tradingsymbol": "NIFTY26D2225750PE",
                "name": "NIFTY",
                "instrument_type": "PE",
                "segment": "NFO-OPT",
                "lot_size": 65,
                "tick_size": 0.05,
                "expiry": "2026-12-22",
                "strike": 25750,
            },
            {
                "instrument_token": 13,
                "exchange": "NFO",
                "tradingsymbol": "NIFTY26D2225800CE",
                "name": "NIFTY",
                "instrument_type": "CE",
                "segment": "NFO-OPT",
                "lot_size": 65,
                "tick_size": 0.05,
                "expiry": "2026-12-22",
                "strike": 25800,
            },
            {
                "instrument_token": 14,
                "exchange": "NFO",
                "tradingsymbol": "NIFTY26D2925750CE",
                "name": "NIFTY",
                "instrument_type": "CE",
                "segment": "NFO-OPT",
                "lot_size": 65,
                "tick_size": 0.05,
                "expiry": "2026-12-29",
                "strike": 25750,
            },
        ]
    )


def test_nearest_expiry_and_atm_candidates(tmp_db):
    store = InstrumentStore(tmp_db)
    _seed(store)
    rows = store.nifty_options()
    assert nearest_expiry(rows, date(2026, 12, 21)) == date(2026, 12, 22)
    chosen = candidate_rows(store, 25728.55, date(2026, 12, 21), classify_regime("2026-12-21", 0.8))
    symbols = {row["tradingsymbol"] for row in chosen}
    assert "NIFTY26D2225750CE" in symbols
    assert "NIFTY26D2225750PE" not in symbols
    assert all(str(row["expiry"])[:10] == "2026-12-22" for row in chosen)


def test_pick_affordable_prefers_atm(tmp_db):
    store = InstrumentStore(tmp_db)
    _seed(store)
    rows = candidate_rows(store, 25728.55, date(2026, 12, 21))
    prices = {
        "NFO:NIFTY26D2225750CE": 119.1,
        "NFO:NIFTY26D2225800CE": 93.05,
        "NFO:NIFTY26D2225750PE": 96.5,
    }
    picked = pick_affordable(rows, prices, 25728.55, budget=12_000)
    symbols = {row["tradingsymbol"] for row in picked}
    assert symbols == {"NIFTY26D2225750CE", "NIFTY26D2225750PE"}


def test_option_quality_allows_nifty_ce_when_index_watched():
    now = datetime(2026, 12, 21, 10, 0, tzinfo=IST)
    start = datetime(2026, 12, 21, 9, 30, tzinfo=IST)
    bars = [Bar(start + timedelta(minutes=5 * i), 100, 102, 99.5, 101 + i, 10000) for i in range(5)]
    proposal = TradeProposal(
        instrument="NFO:NIFTY26D2225750CE",
        book="index_option",
        side="BUY",
        entry_price=103.5,
        stop_loss=99.5,
        target=109.5,
        thesis="ATM CE opening range breakout with volume.",
        evidence=["bars:NFO:NIFTY26D2225750CE", "setup:opening_range_breakout"],
        invalidation="Premium falls back below the opening range.",
        confidence=0.55,
        setup="opening_range_breakout",
        created_at=now,
        expires_at=now + timedelta(seconds=60),
    )
    report = {
        "watchlist": {"items": [{"instrument": "NSE:NIFTY 50", "excluded": False}]},
        "regime": classify_regime("2026-12-21", 0.8).model_dump(),
        "event_cards": [],
        "sources": ["test"],
    }
    ok, reasons, _ = evaluate_quality(proposal, report, bars, first_trade=True)
    assert ok, reasons
