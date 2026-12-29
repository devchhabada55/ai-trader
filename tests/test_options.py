from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from trader.data.instruments import InstrumentStore
from trader.paper.quality import evaluate_quality
from trader.schemas.proposal import TradeProposal
from trader.strategy.options import candidate_rows, nearest_expiry, pick_affordable
from trader.strategy.setups import SetupEngine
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
            {
                "instrument_token": 21,
                "exchange": "NSE",
                "tradingsymbol": "NIFTY BANK",
                "name": "NIFTY BANK",
                "instrument_type": "EQ",
                "segment": "INDICES",
                "lot_size": 1,
                "tick_size": 0.05,
            },
            {
                "instrument_token": 22,
                "exchange": "NFO",
                "tradingsymbol": "BANKNIFTY26DEC52000CE",
                "name": "BANKNIFTY",
                "instrument_type": "CE",
                "segment": "NFO-OPT",
                "lot_size": 30,
                "tick_size": 0.05,
                "expiry": "2026-12-29",
                "strike": 52000,
            },
            {
                "instrument_token": 23,
                "exchange": "NFO",
                "tradingsymbol": "BANKNIFTY26DEC52000PE",
                "name": "BANKNIFTY",
                "instrument_type": "PE",
                "segment": "NFO-OPT",
                "lot_size": 30,
                "tick_size": 0.05,
                "expiry": "2026-12-29",
                "strike": 52000,
            },
            {
                "instrument_token": 24,
                "exchange": "NFO",
                "tradingsymbol": "BANKNIFTY27JAN52000CE",
                "name": "BANKNIFTY",
                "instrument_type": "CE",
                "segment": "NFO-OPT",
                "lot_size": 30,
                "tick_size": 0.05,
                "expiry": "2027-01-25",
                "strike": 52000,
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
    now = datetime(2026, 12, 21, 10, 0, tzinfo=IST)
    prices = {
        "NFO:NIFTY26D2225750CE": {"last": 119.1, "bid": 118.9, "ask": 119.3, "timestamp": now.isoformat()},
        "NFO:NIFTY26D2225800CE": {"last": 93.05, "bid": 92.9, "ask": 93.2, "timestamp": now.isoformat()},
        "NFO:NIFTY26D2225750PE": {"last": 96.5, "bid": 96.3, "ask": 96.7, "timestamp": now.isoformat()},
    }
    picked = pick_affordable(rows, prices, 25728.55, budget=12_000, now=now)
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


def test_banknifty_monthly_candidates_include_puts_and_skip_next_month(tmp_db):
    store = InstrumentStore(tmp_db)
    _seed(store)
    rows = store.banknifty_options()
    assert nearest_expiry(rows, date(2026, 12, 21)) == date(2026, 12, 29)
    chosen = candidate_rows(
        store,
        52040.0,
        date(2026, 12, 21),
        classify_regime("2026-12-21", 0.0),
        underlying="BANKNIFTY",
    )
    symbols = {row["tradingsymbol"] for row in chosen}
    assert symbols == {"BANKNIFTY26DEC52000CE", "BANKNIFTY26DEC52000PE"}
    prices = {
        "NFO:BANKNIFTY26DEC52000CE": {"last": 320.0, "bid": 319.5, "ask": 320.5, "timestamp": "2026-12-21T10:00:00+05:30"},
        "NFO:BANKNIFTY26DEC52000PE": {"last": 280.0, "bid": 279.5, "ask": 280.5, "timestamp": "2026-12-21T10:00:00+05:30"},
    }
    picked = pick_affordable(
        chosen,
        prices,
        52040.0,
        budget=12_000,
        option_types=("CE", "PE"),
        now=datetime(2026, 12, 21, 10, 0, tzinfo=IST),
    )
    assert {row["tradingsymbol"] for row in picked} == {"BANKNIFTY26DEC52000CE", "BANKNIFTY26DEC52000PE"}


def test_option_quality_allows_banknifty_call_when_index_watched():
    now = datetime(2026, 12, 21, 10, 0, tzinfo=IST)
    start = datetime(2026, 12, 21, 9, 30, tzinfo=IST)
    bars = [Bar(start + timedelta(minutes=5 * i), 100, 102, 99.5, 101 + i, 10000) for i in range(5)]
    proposal = TradeProposal(
        instrument="NFO:BANKNIFTY26DEC52000CE",
        book="index_option",
        side="BUY",
        entry_price=103.5,
        stop_loss=98.33,
        target=113.85,
        thesis="ATM Bank Nifty monthly call opening range breakout.",
        evidence=["bars:NFO:BANKNIFTY26DEC52000CE", "setup:opening_range_breakout"],
        invalidation="Premium falls 5% from entry.",
        confidence=0.55,
        setup="opening_range_breakout",
        created_at=now,
        expires_at=now + timedelta(seconds=60),
    )
    report = {
        "watchlist": {"items": [{"instrument": "NSE:NIFTY BANK", "excluded": False}]},
        "regime": classify_regime("2026-12-21", 0.8).model_dump(),
        "event_cards": [],
        "sources": ["test"],
    }
    ok, reasons, _ = evaluate_quality(proposal, report, bars, first_trade=True)
    assert ok, reasons


def test_option_setup_uses_five_percent_stop_and_ten_percent_target():
    now = datetime(2026, 12, 21, 9, 40, tzinfo=IST)
    start = datetime(2026, 12, 21, 9, 15, tzinfo=IST)
    bars = []
    for i in range(3):
        bars.append(Bar(start + timedelta(minutes=5 * i), 100, 102, 99.5, 101, 10000))
    bars.append(Bar(start + timedelta(minutes=15), 101, 101.4, 100.8, 101.1, 9000))
    bars.append(Bar(start + timedelta(minutes=20), 101.2, 104, 101.0, 103.5, 25000))
    proposals = SetupEngine().evaluate(
        "NFO:NIFTY26D2225750CE",
        bars,
        classify_regime("2026-12-21", 0.8),
        now=now,
        book="index_option",
    )
    assert proposals
    proposal = proposals[0]
    assert proposal.stop_loss == round(103.5 * 0.95, 2)
    assert proposal.target == round(103.5 * 1.10, 2)


def test_nfo_setup_defaults_to_index_option_book():
    now = datetime(2026, 12, 21, 9, 40, tzinfo=IST)
    start = datetime(2026, 12, 21, 9, 15, tzinfo=IST)
    bars = []
    for i in range(3):
        bars.append(Bar(start + timedelta(minutes=5 * i), 100, 102, 99.5, 101, 10000))
    bars.append(Bar(start + timedelta(minutes=15), 101, 101.4, 100.8, 101.1, 9000))
    bars.append(Bar(start + timedelta(minutes=20), 101.2, 104, 101.0, 103.5, 25000))
    proposals = SetupEngine().evaluate(
        "NFO:NIFTY26D2225750CE",
        bars,
        classify_regime("2026-12-21", 0.8),
        now=now,
    )
    assert proposals
    assert all(item.book == "index_option" for item in proposals)
    assert SetupEngine().evaluate(
        "NFO:NIFTY26DECFUT",
        bars,
        classify_regime("2026-12-21", 0.8),
        now=now,
    ) == []


def test_underlying_opening_range_maps_index_direction_to_ce_or_pe():
    now = datetime(2026, 12, 21, 9, 40, tzinfo=IST)
    start = datetime(2026, 12, 21, 9, 15, tzinfo=IST)
    up = []
    down = []
    for i in range(3):
        up.append(Bar(start + timedelta(minutes=5 * i), 100, 102, 99.5, 101, 10000))
        down.append(Bar(start + timedelta(minutes=5 * i), 100, 100.5, 98, 99, 10000))
    up.append(Bar(start + timedelta(minutes=15), 101, 101.4, 100.8, 101.1, 9000))
    up.append(Bar(start + timedelta(minutes=20), 101.2, 104, 101.0, 103.5, 25000))
    down.append(Bar(start + timedelta(minutes=15), 99, 99.2, 98.6, 98.9, 9000))
    down.append(Bar(start + timedelta(minutes=20), 98.8, 99.0, 96.0, 96.5, 25000))
    engine = SetupEngine()
    bull = engine.evaluate_underlying(
        "NSE:NIFTY 50",
        up,
        classify_regime("2026-12-21", 0.8),
        now=now,
    )
    bear = engine.evaluate_underlying(
        "NSE:NIFTY BANK",
        down,
        classify_regime("2026-12-21", -0.8),
        now=now,
    )
    assert any(item.setup == "opening_range_breakout" and item.direction == "CE" for item in bull)
    assert any(item.setup == "opening_range_breakout" and item.direction == "PE" for item in bear)
    proposal = engine.option_proposal("NFO:NIFTY26D2225750CE", 103.5, bull[0], "NSE:NIFTY 50", now)
    assert proposal.book == "index_option"
    assert proposal.entry_price == 103.5
    assert proposal.evidence[0] == "bars:NSE:NIFTY 50"


def test_morning_momentum_chase_setup():
    now = datetime(2026, 12, 21, 10, 5, tzinfo=IST)
    start = datetime(2026, 12, 21, 9, 30, tzinfo=IST)
    bars = [
        Bar(start + timedelta(minutes=5 * i), 100 + i, 101 + i, 99.8 + i, 100.6 + i, 12000 if i == 6 else 9000)
        for i in range(7)
    ]
    proposals = SetupEngine().evaluate(
        "NFO:NIFTY26D2225750CE",
        bars,
        classify_regime("2026-12-21", 0.8),
        now=now,
        book="index_option",
    )
    assert any(item.setup == "momentum_chase" for item in proposals)


def test_option_quality_allows_banknifty_put_when_index_watched():
    now = datetime(2026, 12, 21, 10, 0, tzinfo=IST)
    start = datetime(2026, 12, 21, 9, 30, tzinfo=IST)
    bars = [Bar(start + timedelta(minutes=5 * i), 110 - i, 111 - i, 108 - i, 109 - i, 10000) for i in range(5)]
    proposal = TradeProposal(
        instrument="NFO:BANKNIFTY26DEC52000PE",
        book="index_option",
        side="BUY",
        entry_price=103.5,
        stop_loss=98.33,
        target=113.85,
        thesis="ATM Bank Nifty monthly put opening range breakout.",
        evidence=["bars:NFO:BANKNIFTY26DEC52000PE", "setup:opening_range_breakout"],
        invalidation="Premium falls 5% from entry.",
        confidence=0.55,
        setup="opening_range_breakout",
        created_at=now,
        expires_at=now + timedelta(seconds=60),
    )
    report = {
        "watchlist": {"items": [{"instrument": "NSE:NIFTY BANK", "excluded": False}]},
        "regime": classify_regime("2026-12-21", -0.8).model_dump(),
        "event_cards": [],
        "sources": ["test"],
    }
    ok, reasons, _ = evaluate_quality(proposal, report, bars, first_trade=True)
    assert ok, reasons
