"""Step 3 P1 regression tests: options expiry, spread filter, ask affordability,
regime refresh & afternoon handling, duplicate-entry/cooldown guards,
instrument master refresh, and dashboard/research consistency.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from trader.agents.analysts import TechnicalAnalyst
from trader.backtest.costs import apply_slippage, option_round_trip_cost
from trader.data.instruments import InstrumentStore, validate_instrument_rows
from trader.db import kv_set
from trader.interfaces.app import create_app
from trader.paper.quotes import spread_pct, validate_entry_quote
from trader.paper.session import PaperSession
from trader.risk.engine import RiskEngine, RiskState
from trader.schemas.cards import RegimeTag
from trader.schemas.proposal import TradeProposal
from trader.strategy.options import (
    candidate_rows,
    expiry_rule_for,
    nearest_expiry,
    pick_affordable,
    select_expiry,
)
from trader.strategy.regime import (
    classify_regime,
    effective_option_regime,
    refresh_regime_from_bars,
)
from trader.strategy.setups import Bar

IST = ZoneInfo("Asia/Kolkata")


def _book(
    last: float,
    *,
    bid: float | None = None,
    ask: float | None = None,
    ts: datetime | None = None,
) -> dict:
    q: dict = {
        "last_price": last,
        "depth": {
            "buy": [{"price": bid if bid is not None else round(last - 0.25, 2)}]
            if (bid is None or bid > 0)
            else [],
            "sell": [{"price": ask if ask is not None else round(last + 0.25, 2)}]
            if (ask is None or ask > 0)
            else [],
        },
    }
    if ts is not None:
        q["timestamp"] = ts.isoformat()
    return q


def _opt_row(
    token: int,
    symbol: str,
    name: str,
    opt_type: str,
    expiry: str,
    strike: float,
    lot_size: int = 30,
) -> dict:
    return {
        "instrument_token": token,
        "exchange": "NFO",
        "tradingsymbol": symbol,
        "name": name,
        "instrument_type": opt_type,
        "segment": "NFO-OPT",
        "lot_size": lot_size,
        "tick_size": 0.05,
        "expiry": expiry,
        "strike": strike,
    }


def _fut_row(token: int, symbol: str, name: str, expiry: str, lot_size: int = 30) -> dict:
    return {
        "instrument_token": token,
        "exchange": "NFO",
        "tradingsymbol": symbol,
        "name": name,
        "instrument_type": "FUT",
        "segment": "NFO-FUT",
        "lot_size": lot_size,
        "tick_size": 0.05,
        "expiry": expiry,
        "strike": 0.0,
    }


def _index_rows() -> list[dict]:
    return [
        {
            "instrument_token": 1,
            "exchange": "NSE",
            "tradingsymbol": "NIFTY 50",
            "name": "NIFTY 50",
            "instrument_type": "EQ",
            "segment": "INDICES",
            "lot_size": 1,
            "tick_size": 0.05,
            "expiry": None,
            "strike": 0.0,
        },
        {
            "instrument_token": 2,
            "exchange": "NSE",
            "tradingsymbol": "NIFTY BANK",
            "name": "NIFTY BANK",
            "instrument_type": "EQ",
            "segment": "INDICES",
            "lot_size": 1,
            "tick_size": 0.05,
            "expiry": None,
            "strike": 0.0,
        },
    ]


def _orb_bars(day: date = date(2026, 12, 21), extra_bars: int = 0, base: float = 80.0) -> list[Bar]:
    t0 = datetime(day.year, day.month, day.day, 9, 15, tzinfo=IST)
    bars = [
        Bar(t0 + timedelta(minutes=0), base, base + 2.0, base - 1.0, base + 1.0, 12000),
        Bar(t0 + timedelta(minutes=5), base + 1.0, base + 3.0, base, base + 2.0, 12000),
        Bar(t0 + timedelta(minutes=10), base + 2.0, base + 4.0, base + 1.0, base + 3.0, 12000),
        Bar(t0 + timedelta(minutes=15), base + 3.0, base + 4.0, base + 2.0, base + 3.5, 13000),
    ]
    for i in range(extra_bars):
        bars.append(
            Bar(
                t0 + timedelta(minutes=20 + 5 * i),
                base + 3.0,
                base + 3.8,
                base + 2.2,
                base + 3.4,
                13000,
            )
        )
    # Breakout bar at the end
    bars.append(
        Bar(
            t0 + timedelta(minutes=20 + 5 * extra_bars),
            base + 3.5,
            base + 6.5,
            base + 3.2,
            base + 6.0,
            26000,
        )
    )
    return bars


def _session_with_report(tmp_db, day: str = "2026-12-21", regime: RegimeTag | None = None):
    session = PaperSession()
    tag = regime or classify_regime(day, 0.0)
    report = {
        "trade_date": day,
        "watchlist": {
            "items": [
                {"instrument": "NSE:NIFTY 50", "excluded": False},
                {"instrument": "NSE:NIFTY BANK", "excluded": False},
            ]
        },
        "regime": tag.model_dump(),
        "event_cards": [],
        "sources": ["test"],
    }
    kv_set(f"paper_research_{day}", True, tmp_db)
    session.research.update_report(report)
    return session, report, session.instruments, session.journal, session.paper, session.research


# ---------------------------------------------------------------------------
# 1. Bank Nifty monthly expiry enforcement & Nifty expiry preservation
# ---------------------------------------------------------------------------


def test_banknifty_monthly_expiry_selection_prefers_monthly_over_weekly(tmp_db):
    store = InstrumentStore(tmp_db)
    store.replace_all(
        _index_rows()
        + [
            # Weekly Bank Nifty contract (earlier expiry) MUST NOT be selected
            _opt_row(101, "BANKNIFTY26D2352000CE", "BANKNIFTY", "CE", "2026-12-23", 52000, 30),
            _opt_row(102, "BANKNIFTY26D2352000PE", "BANKNIFTY", "PE", "2026-12-23", 52000, 30),
            # Current-month monthly contract (must be selected)
            _opt_row(103, "BANKNIFTY26DEC52000CE", "BANKNIFTY", "CE", "2026-12-30", 52000, 30),
            _opt_row(104, "BANKNIFTY26DEC52000PE", "BANKNIFTY", "PE", "2026-12-30", 52000, 30),
            # Next-month monthly contract (must be skipped in favor of current month)
            _opt_row(105, "BANKNIFTY27JAN52000CE", "BANKNIFTY", "CE", "2027-01-27", 52000, 30),
            _fut_row(201, "BANKNIFTY26DECFUT", "BANKNIFTY", "2026-12-30", 30),
        ]
    )
    assert expiry_rule_for("BANKNIFTY") == "monthly"
    assert expiry_rule_for("NIFTY") == "nearest"

    expiry, reason = select_expiry(
        store.banknifty_options(),
        date(2026, 12, 21),
        underlying="BANKNIFTY",
        futures_rows=store.banknifty_futures(),
    )
    assert expiry == date(2026, 12, 30)
    assert "monthly" in reason

    chosen = candidate_rows(
        store,
        52020.0,
        date(2026, 12, 21),
        classify_regime("2026-12-21", 0.0),
        underlying="BANKNIFTY",
    )
    assert {r["tradingsymbol"] for r in chosen} == {
        "BANKNIFTY26DEC52000CE",
        "BANKNIFTY26DEC52000PE",
    }


def test_banknifty_missing_monthly_contract_rejects_rather_than_substituting_weekly(tmp_db):
    store = InstrumentStore(tmp_db)
    store.replace_all(
        _index_rows()
        + [
            # Only weekly contracts exist — no monthly contract in instrument master
            _opt_row(101, "BANKNIFTY26D2352000CE", "BANKNIFTY", "CE", "2026-12-23", 52000, 30),
            _opt_row(102, "BANKNIFTY26D2352000PE", "BANKNIFTY", "PE", "2026-12-23", 52000, 30),
        ]
    )
    expiry, reason = select_expiry(
        store.banknifty_options(),
        date(2026, 12, 21),
        underlying="BANKNIFTY",
        futures_rows=store.banknifty_futures(),
    )
    assert expiry is None
    assert "weekly" in reason or "monthly" in reason

    chosen = candidate_rows(
        store,
        52020.0,
        date(2026, 12, 21),
        classify_regime("2026-12-21", 0.0),
        underlying="BANKNIFTY",
    )
    assert chosen == []


def test_banknifty_monthly_expiry_holiday_uses_exchange_date_not_hardcoded_thursday(tmp_db):
    # Suppose last Thursday 2026-12-31 is an exchange holiday so NSE moves monthly expiry to Wednesday 2026-12-30
    # (or even Tuesday 2026-12-29 / Monday 2026-12-28). Selection must trust actual instrument master expiry.
    holiday_expiry = date(2026, 12, 29)  # Tuesday, NOT Thursday
    assert holiday_expiry.weekday() != 3

    store = InstrumentStore(tmp_db)
    store.replace_all(
        _index_rows()
        + [
            _opt_row(103, "BANKNIFTY26DEC52000CE", "BANKNIFTY", "CE", holiday_expiry.isoformat(), 52000, 30),
            _opt_row(104, "BANKNIFTY26DEC52000PE", "BANKNIFTY", "PE", holiday_expiry.isoformat(), 52000, 30),
            _fut_row(201, "BANKNIFTY26DECFUT", "BANKNIFTY", holiday_expiry.isoformat(), 30),
        ]
    )
    expiry, _ = select_expiry(
        store.banknifty_options(),
        date(2026, 12, 21),
        underlying="BANKNIFTY",
        futures_rows=store.banknifty_futures(),
    )
    assert expiry == holiday_expiry


def test_nifty_nearest_expiry_behavior_unchanged_and_rejects_expired(tmp_db):
    store = InstrumentStore(tmp_db)
    store.replace_all(
        _index_rows()
        + [
            # Expired contract (must be ignored)
            _opt_row(10, "NIFTY26D1525750CE", "NIFTY", "CE", "2026-12-15", 25750, 65),
            # Current nearest weekly contract (must be chosen for NIFTY)
            _opt_row(11, "NIFTY26D2225750CE", "NIFTY", "CE", "2026-12-22", 25750, 65),
            _opt_row(12, "NIFTY26D2225750PE", "NIFTY", "PE", "2026-12-22", 25750, 65),
            # Monthly contract later
            _opt_row(13, "NIFTY26DEC25750CE", "NIFTY", "CE", "2026-12-29", 25750, 65),
        ]
    )
    assert nearest_expiry(store.nifty_options(), date(2026, 12, 21)) == date(2026, 12, 22)
    expiry, _ = select_expiry(store.nifty_options(), date(2026, 12, 21), underlying="NIFTY")
    assert expiry == date(2026, 12, 22)
    # If all contracts are expired, reject cleanly
    assert nearest_expiry(store.nifty_options(), date(2027, 1, 5)) is None
    assert select_expiry(store.nifty_options(), date(2027, 1, 5), underlying="NIFTY")[0] is None


# ---------------------------------------------------------------------------
# 2. Maximum bid/ask spread filter & quote validation
# ---------------------------------------------------------------------------


def test_spread_filter_rejects_excessive_spread_in_selection_and_entry(tmp_db):
    # bid=100, ask=103 -> midpoint=101.5 -> spread_pct = 3/101.5*100 = 2.9557% > 1.5%
    assert abs(spread_pct(100.0, 103.0) - (3.0 / 101.5 * 100.0)) < 1e-6
    now = datetime(2026, 12, 21, 9, 45, tzinfo=IST)
    wide = _book(101.5, bid=100.0, ask=103.0, ts=now)
    res = validate_entry_quote(wide, now=now, max_spread_pct=1.5, max_age_seconds=120)
    assert not res.ok
    assert "spread" in (res.reason or "")
    assert res.spread_pct is not None and res.spread_pct > 1.5

    # Selection rejects wide spread
    row = _opt_row(11, "NIFTY26D2225750CE", "NIFTY", "CE", "2026-12-22", 25750, 65)
    diag: list[dict] = []
    picked = pick_affordable(
        [row],
        {"NFO:NIFTY26D2225750CE": wide},
        25750.0,
        budget=12_000,
        max_spread_pct=1.5,
        now=now,
        diagnostics=diag,
    )
    assert picked == []
    assert diag and "spread" in (diag[0]["reason"] or "")

    # Entry path ALSO enforces spread filter immediately before entry
    session, report, store, journal, paper, _ = _session_with_report(tmp_db)
    store.replace_all(_index_rows() + [row])
    session._maybe_enter(
        "2026-12-21",
        report,
        {"NFO:NIFTY26D2225750CE": _orb_bars()},
        {"NFO:NIFTY26D2225750CE": wide},
        now,
    )
    assert paper.positions() == []
    assert journal.trades_on("2026-12-21") == []
    signals = journal.signals_on("2026-12-21")
    assert signals and signals[0]["status"] == "rejected"
    assert "spread" in (signals[0]["reason"] or "")


def test_spread_filter_accepts_valid_spread(tmp_db):
    now = datetime(2026, 12, 21, 9, 45, tzinfo=IST)
    # bid=100.0, ask=101.0 -> spread_pct = 1/100.5*100 = 0.995% <= 1.5%
    tight = _book(100.5, bid=100.0, ask=101.0, ts=now)
    res = validate_entry_quote(tight, now=now, max_spread_pct=1.5, max_age_seconds=120)
    assert res.ok
    assert res.spread_pct is not None and res.spread_pct < 1.5

    row = _opt_row(11, "NIFTY26D2225750CE", "NIFTY", "CE", "2026-12-22", 25750, 65)
    picked = pick_affordable(
        [row],
        {"NFO:NIFTY26D2225750CE": tight},
        25750.0,
        budget=12_000,
        max_spread_pct=1.5,
        now=now,
    )
    assert len(picked) == 1
    assert picked[0]["tradingsymbol"] == "NIFTY26D2225750CE"


def test_quote_validation_rejects_missing_bid_ask_last_only_zero_negative_crossed():
    now = datetime(2026, 12, 21, 9, 45, tzinfo=IST)
    # Last-only float must never substitute for ask
    assert not validate_entry_quote(100.0, now=now).ok
    # Missing bid or ask
    stamp = now.isoformat()
    assert not validate_entry_quote({"last": 100.0, "bid": 99.5, "ask": None, "timestamp": stamp}, now=now).ok
    assert not validate_entry_quote({"last": 100.0, "bid": None, "ask": 100.5, "timestamp": stamp}, now=now).ok
    # Zero or negative prices
    assert not validate_entry_quote({"last": 100.0, "bid": 0.0, "ask": 100.5, "timestamp": stamp}, now=now).ok
    assert not validate_entry_quote({"last": 100.0, "bid": -1.0, "ask": 100.5, "timestamp": stamp}, now=now).ok
    assert not validate_entry_quote({"last": 100.0, "bid": 100.0, "ask": 0.0, "timestamp": stamp}, now=now).ok
    # Crossed book: ask < bid
    crossed = validate_entry_quote({"last": 100.0, "bid": 101.0, "ask": 100.0, "timestamp": stamp}, now=now)
    assert not crossed.ok
    assert "ask" in (crossed.reason or "")


def test_quote_validation_rejects_stale_quote_timestamp():
    now = datetime(2026, 12, 21, 9, 45, tzinfo=IST)
    stale_quote = _book(100.0, bid=99.8, ask=100.2, ts=now - timedelta(seconds=180))
    res = validate_entry_quote(stale_quote, now=now, max_spread_pct=1.5, max_age_seconds=120)
    assert not res.ok
    assert "stale" in (res.reason or "")

    fresh_quote = _book(100.0, bid=99.8, ask=100.2, ts=now - timedelta(seconds=30))
    assert validate_entry_quote(fresh_quote, now=now, max_spread_pct=1.5, max_age_seconds=120).ok


# ---------------------------------------------------------------------------
# 3. Correct ask-based option affordability
# ---------------------------------------------------------------------------


def test_ask_based_affordability_rejects_when_last_affordable_but_ask_not():
    now = datetime(2026, 12, 21, 9, 45, tzinfo=IST)
    row = _opt_row(11, "NIFTY26D2225750CE", "NIFTY", "CE", "2026-12-22", 25750, 65)
    # Budget = 12,000.
    # last = 180 -> 180 * 65 = 11,700 (looks affordable if using last!).
    # bid = 184.0, ask = 186.0 (spread = 1.08% <= 1.5%):
    # ask + slippage = 186.0 * 1.0008 = 186.1488 -> premium = 12,099.67 + charges > 12,000!
    quote = _book(180.0, bid=184.0, ask=186.0, ts=now)
    diag: list[dict] = []
    picked = pick_affordable(
        [row],
        {"NFO:NIFTY26D2225750CE": quote},
        25750.0,
        budget=12_000,
        max_spread_pct=1.5,
        now=now,
        diagnostics=diag,
    )
    assert picked == []
    assert diag and "exceeds budget" in (diag[0]["reason"] or "")


def test_one_lot_exceeding_budget_including_slippage_and_charges_rejected_no_rounding():
    now = datetime(2026, 12, 21, 9, 45, tzinfo=IST)
    row = _opt_row(11, "NIFTY26D2225750CE", "NIFTY", "CE", "2026-12-22", 25750, 65)
    # Exact boundary test: ask=184.0 -> 184 * 65 = 11,960 (under 12,000 raw),
    # but with slippage (0.08%) + round-trip brokerage/STT/GST (~56 INR) total exceeds 12,000!
    ask = 184.0
    ask_fill = apply_slippage(ask, "BUY")
    premium = ask_fill * 65
    charges = option_round_trip_cost(premium, premium)["total"]
    assert ask * 65 < 12_000
    assert premium + charges > 12_000

    quote = _book(183.5, bid=183.2, ask=ask, ts=now)
    picked = pick_affordable(
        [row],
        {"NFO:NIFTY26D2225750CE": quote},
        25750.0,
        budget=12_000,
        max_spread_pct=1.5,
        now=now,
    )
    assert picked == []

    # RiskEngine must also reject 1 lot (never round up or ignore charges)
    engine = RiskEngine()
    proposal = TradeProposal(
        instrument="NFO:NIFTY26D2225750CE",
        book="index_option",
        side="BUY",
        entry_price=ask_fill,
        stop_loss=round(ask_fill * 0.95, 2),
        target=round(ask_fill * 1.10, 2),
        thesis="test",
        evidence=["test"],
        invalidation="test",
        confidence=0.7,
        setup="opening_range_breakout",
        created_at=now,
        expires_at=now + timedelta(seconds=60),
    )
    decision = engine.evaluate(
        proposal,
        RiskState(capital=100_000.0, cash=100_000.0),
        regime=classify_regime("2026-12-21", 0.0),
        option_lot=65,
        now=now,
    )
    assert decision.action == "reject"
    assert decision.quantity == 0


def test_size_factor_enforced_in_pick_affordable_and_risk_engine():
    now = datetime(2026, 12, 21, 9, 45, tzinfo=IST)
    row = _opt_row(11, "NIFTY26D2225750CE", "NIFTY", "CE", "2026-12-22", 25750, 65)
    # ask=120 -> 1 lot costs ~7,860 -> affordable at size_factor=1.0 (12,000),
    # NOT affordable at size_factor=0.5 (6,000)!
    quote = _book(120.0, bid=119.6, ask=120.0, ts=now)
    picked_full = pick_affordable(
        [row],
        {"NFO:NIFTY26D2225750CE": quote},
        25750.0,
        budget=12_000,
        size_factor=1.0,
        now=now,
    )
    assert len(picked_full) == 1

    picked_half = pick_affordable(
        [row],
        {"NFO:NIFTY26D2225750CE": quote},
        25750.0,
        budget=12_000,
        size_factor=0.5,
        now=now,
    )
    assert picked_half == []

    # Combined open risk cap also enforced in pick_affordable
    picked_no_risk_room = pick_affordable(
        [row],
        {"NFO:NIFTY26D2225750CE": quote},
        25750.0,
        budget=12_000,
        size_factor=1.0,
        used_open_risk=1450.0,  # combined cap is 1.5% of 100k = 1500; 1 lot stop risk is ~390
        now=now,
    )
    assert picked_no_risk_room == []


# ---------------------------------------------------------------------------
# 4. Regime refresh and afternoon handling
# ---------------------------------------------------------------------------


def test_regime_refreshes_from_completed_candles_without_repeating_research_and_resists_single_candle_noise(
    tmp_db,
):
    day = date(2026, 12, 21)
    t0 = datetime(2026, 12, 21, 9, 15, tzinfo=IST)
    # Morning starts mixed (open=25000, close ~25020 -> +0.08%)
    bars_morning = [
        Bar(t0 + timedelta(minutes=0), 25000, 25030, 24990, 25010, 1000),
        Bar(t0 + timedelta(minutes=5), 25010, 25040, 25000, 25020, 1000),
        Bar(t0 + timedelta(minutes=10), 25020, 25045, 25005, 25025, 1000),
    ]
    current, _, _ = refresh_regime_from_bars(
        "2026-12-21", bars_morning, now=t0 + timedelta(minutes=15)
    )
    assert current.regime == "mixed"
    assert current.regime_confidence is not None

    # A single noisy bullish spike candle (+0.7%) must NOT flip regime immediately
    bars_single_spike = bars_morning + [
        Bar(t0 + timedelta(minutes=15), 25025, 25190, 25020, 25180, 1000),  # +0.72%
    ]
    after_noise, changed_noise, _ = refresh_regime_from_bars(
        "2026-12-21", bars_single_spike, current=current, now=t0 + timedelta(minutes=20)
    )
    assert after_noise.regime == "mixed"
    assert not changed_noise

    # Second consecutive completed candle confirming >= +0.6% transitions cleanly to strong_bull
    bars_confirmed = bars_single_spike + [
        Bar(t0 + timedelta(minutes=20), 25180, 25210, 25160, 25200, 1000),  # +0.80%
    ]
    confirmed, changed_conf, _ = refresh_regime_from_bars(
        "2026-12-21", bars_confirmed, current=after_noise, now=t0 + timedelta(minutes=25)
    )
    assert confirmed.regime == "strong_bull"
    assert changed_conf
    assert confirmed.allow_ce and not confirmed.allow_pe

    # PaperSession._maybe_refresh_regime refreshes on schedule without calling research.run()
    session, report, _, _, _, research = _session_with_report(
        tmp_db, day="2026-12-21", regime=current
    )
    run_calls = {"n": 0}
    orig_run = research.run

    def _counting_run(*args, **kwargs):
        run_calls["n"] += 1
        return orig_run(*args, **kwargs)

    research.run = _counting_run  # type: ignore[method-assign]
    kv_set(
        "paper_research_2026-12-21",
        {"regime_refreshed_at": (t0 + timedelta(minutes=15)).isoformat()},
        tmp_db,
    )
    # Only 5 minutes elapsed (< 15m interval): no refresh yet
    report_early = session._maybe_refresh_regime(
        "2026-12-21", report, {"NSE:NIFTY 50": bars_confirmed}, t0 + timedelta(minutes=20)
    )
    assert report_early["regime"]["regime"] == "mixed"
    assert run_calls["n"] == 0
    # 15 minutes elapsed: refreshes regime deterministically without re-running news/LLM research
    report_refreshed = session._maybe_refresh_regime(
        "2026-12-21", report_early, {"NSE:NIFTY 50": bars_confirmed}, t0 + timedelta(minutes=30)
    )
    assert report_refreshed["regime"]["regime"] == "strong_bull"
    assert run_calls["n"] == 0
    assert research.report_on("2026-12-21")["regime"]["regime"] == "strong_bull"


def test_afternoon_plan_not_vetoed_by_stale_morning_ce_only_regime(tmp_db):
    # Morning regime was strong_bull (allow_ce=True, allow_pe=False).
    # Afternoon MTF plan turns bearish and prefers PE.
    morning_bull = classify_regime("2026-12-21", 0.9)
    assert morning_bull.allow_ce and not morning_bull.allow_pe

    afternoon_plan = {
        "nifty": {"bias": "bearish", "prefer": "PE", "confidence": 0.72},
        "banknifty": {"bias": "bearish", "prefer": "PE", "confidence": 0.72},
        "source": "deterministic_mtf",
    }
    eff = effective_option_regime(morning_bull, afternoon_plan, "NFO:NIFTY26D2225750PE")
    assert eff.allow_pe is True
    assert eff.allow_ce is True
    # Regime confidence remains distinct from afternoon chart/trade confidence
    assert eff.regime_confidence == morning_bull.regime_confidence

    # Verify full entry path in PaperSession allows the afternoon PE trade
    session, report, store, journal, paper, _ = _session_with_report(
        tmp_db, day="2026-12-21", regime=morning_bull
    )
    pe_row = _opt_row(12, "NIFTY26D2225750PE", "NIFTY", "PE", "2026-12-22", 25750, 65)
    store.replace_all(_index_rows() + [pe_row])
    kv_set("paper_mtf_2026-12-21", afternoon_plan, tmp_db)
    afternoon_now = datetime(2026, 12, 21, 13, 45, tzinfo=IST)
    index_bars = [
        Bar(datetime(2026, 12, 21, 9, 15, tzinfo=IST), 100, 100.5, 98, 99, 10000),
        Bar(datetime(2026, 12, 21, 9, 20, tzinfo=IST), 99, 99.4, 98.2, 98.6, 10000),
        Bar(datetime(2026, 12, 21, 9, 25, tzinfo=IST), 98.6, 99.0, 98.0, 98.4, 10000),
        Bar(datetime(2026, 12, 21, 9, 30, tzinfo=IST), 98.4, 98.8, 97.8, 98.1, 9000),
        Bar(datetime(2026, 12, 21, 13, 40, tzinfo=IST), 98.0, 98.2, 96.0, 96.4, 25000),
    ]
    session._maybe_enter(
        "2026-12-21",
        report,
        {
            "NFO:NIFTY26D2225750PE": _orb_bars(base=100.0),
            "NSE:NIFTY 50": index_bars,
        },
        {
            "NFO:NIFTY26D2225750PE": _book(106.0, bid=105.6, ask=106.4, ts=afternoon_now),
            "NSE:NIFTY 50": 25728.55,
        },
        afternoon_now,
    )
    assert len(paper.positions()) == 1
    assert paper.positions()[0].instrument == "NFO:NIFTY26D2225750PE"


def test_missing_or_incomplete_data_does_not_create_directional_regime():
    # None change pct must return neutral mixed, never bull or bear
    none_tag = classify_regime("2026-12-21", None)
    assert none_tag.regime == "mixed"
    assert none_tag.regime_confidence == 0.0
    assert none_tag.allow_ce and none_tag.allow_pe

    # Empty or insufficient bars must return neutral mixed
    now = datetime(2026, 12, 21, 9, 25, tzinfo=IST)
    empty_tag, _, _ = refresh_regime_from_bars("2026-12-21", [], now=now)
    assert empty_tag.regime == "mixed"
    assert empty_tag.regime_confidence == 0.0

    # Even a single huge bar (< min_bars=3) must not fabricate a directional regime
    t0 = datetime(2026, 12, 21, 9, 15, tzinfo=IST)
    one_bar = [Bar(t0, 25000, 25500, 25000, 25400, 1000)]
    inc_tag, _, _ = refresh_regime_from_bars("2026-12-21", one_bar, now=now)
    assert inc_tag.regime == "mixed"
    assert inc_tag.regime_confidence == 0.0


# ---------------------------------------------------------------------------
# 5. Duplicate-entry protection and stop-loss cooldown
# ---------------------------------------------------------------------------


def test_same_contract_cannot_reenter_after_exit_same_day(tmp_db):
    session, report, store, journal, paper, _ = _session_with_report(tmp_db)
    ce_row = _opt_row(11, "NIFTY26D2225750CE", "NIFTY", "CE", "2026-12-22", 25750, 65)
    store.replace_all(_index_rows() + [ce_row])
    t1 = datetime(2026, 12, 21, 9, 45, tzinfo=IST)
    q1 = {"NFO:NIFTY26D2225750CE": _book(86.0, bid=85.7, ask=86.3, ts=t1)}
    session._maybe_enter("2026-12-21", report, {"NFO:NIFTY26D2225750CE": _orb_bars()}, q1, t1)
    assert len(journal.trades_on("2026-12-21")) == 1

    # Exit the trade profitably at target (no stop-loss cooldown triggered)
    t_exit = datetime(2026, 12, 21, 10, 0, tzinfo=IST)
    pos = paper.positions()[0]
    row_open = journal.open_trades()[0]
    session._close_position(pos, 95.6, "target", row_open, now=t_exit)
    assert paper.positions() == []

    # Attempt re-entry on the exact same contract later on the same day with a fresh signal bar
    t2 = datetime(2026, 12, 21, 10, 30, tzinfo=IST)
    q2 = {"NFO:NIFTY26D2225750CE": _book(86.0, bid=85.7, ask=86.3, ts=t2)}
    session._maybe_enter(
        "2026-12-21", report, {"NFO:NIFTY26D2225750CE": _orb_bars(extra_bars=2)}, q2, t2
    )
    assert paper.positions() == []
    # Rejected order must NOT consume a trade count
    assert len(journal.trades_on("2026-12-21")) == 1
    assert any("already traded" in (s.get("reason") or "") for s in journal.signals_on("2026-12-21"))


def test_duplicate_protection_and_active_signal_guard_survive_restart(tmp_db):
    session1, report, store, journal, paper1, _ = _session_with_report(tmp_db)
    ce1 = _opt_row(11, "NIFTY26D2225750CE", "NIFTY", "CE", "2026-12-22", 25750, 65)
    ce2 = _opt_row(13, "NIFTY26D2225800CE", "NIFTY", "CE", "2026-12-22", 25800, 65)
    store.replace_all(_index_rows() + [ce1, ce2])

    t1 = datetime(2026, 12, 21, 9, 45, tzinfo=IST)
    bars = _orb_bars()
    session1._maybe_enter(
        "2026-12-21",
        report,
        {"NFO:NIFTY26D2225750CE": bars},
        {"NFO:NIFTY26D2225750CE": _book(86.0, bid=85.7, ask=86.3, ts=t1)},
        t1,
    )
    assert len(paper1.positions()) == 1
    t_exit = datetime(2026, 12, 21, 9, 50, tzinfo=IST)
    row_open = journal.open_trades()[0]
    session1._close_position(paper1.positions()[0], 95.6, "target", row_open, now=t_exit)

    # Simulate full process restart: brand-new PaperSession & PaperBroker on same SQLite DB
    session2 = PaperSession()

    t2 = datetime(2026, 12, 21, 10, 15, tzinfo=IST)
    # 1) Same contract still blocked after restart
    session2._maybe_enter(
        "2026-12-21",
        report,
        {"NFO:NIFTY26D2225750CE": _orb_bars(extra_bars=1)},
        {"NFO:NIFTY26D2225750CE": _book(86.0, bid=85.7, ask=86.3, ts=t2)},
        t2,
    )
    assert session2.paper.positions() == []
    # 2) Different strike on same underlying/strategy/direction with the SAME signal bar timestamp is also blocked after restart
    session2._maybe_enter(
        "2026-12-21",
        report,
        {"NFO:NIFTY26D2225800CE": bars},
        {"NFO:NIFTY26D2225800CE": _book(80.0, bid=79.7, ask=80.3, ts=t2)},
        t2,
    )
    assert session2.paper.positions() == []
    assert len(journal.trades_on("2026-12-21")) == 1


def test_stop_loss_cooldown_blocks_same_underlying_and_direction_until_expiry(tmp_db):
    session, report, store, journal, paper, _ = _session_with_report(tmp_db)
    ce1 = _opt_row(11, "NIFTY26D2225750CE", "NIFTY", "CE", "2026-12-22", 25750, 65)
    ce2 = _opt_row(13, "NIFTY26D2225800CE", "NIFTY", "CE", "2026-12-22", 25800, 65)
    store.replace_all(_index_rows() + [ce1, ce2])

    t1 = datetime(2026, 12, 21, 9, 45, tzinfo=IST)
    session._maybe_enter(
        "2026-12-21",
        report,
        {"NFO:NIFTY26D2225750CE": _orb_bars()},
        {"NFO:NIFTY26D2225750CE": _book(86.0, bid=85.7, ask=86.3, ts=t1)},
        t1,
    )
    assert len(paper.positions()) == 1
    # Close via stop-loss at 09:50
    t_sl = datetime(2026, 12, 21, 9, 50, tzinfo=IST)
    row_open = journal.open_trades()[0]
    session._close_position(paper.positions()[0], 79.7, "stop_loss", row_open, now=t_sl)

    # 5 minutes later (inside 15m default cooldown): another NIFTY CE strike must be blocked
    t_during = datetime(2026, 12, 21, 9, 55, tzinfo=IST)
    session._maybe_enter(
        "2026-12-21",
        report,
        {"NFO:NIFTY26D2225800CE": _orb_bars(extra_bars=1)},
        {"NFO:NIFTY26D2225800CE": _book(86.0, bid=85.7, ask=86.3, ts=t_during)},
        t_during,
    )
    assert paper.positions() == []
    assert len(journal.trades_on("2026-12-21")) == 1
    assert any("cooldown" in (s.get("reason") or "") for s in journal.signals_on("2026-12-21"))

    # 16 minutes later (after 15m cooldown): fresh NIFTY CE strike is allowed again
    t_after = datetime(2026, 12, 21, 10, 6, tzinfo=IST)
    session._maybe_enter(
        "2026-12-21",
        report,
        {"NFO:NIFTY26D2225800CE": _orb_bars(extra_bars=2)},
        {"NFO:NIFTY26D2225800CE": _book(86.0, bid=85.7, ask=86.3, ts=t_after)},
        t_after,
    )
    assert len(paper.positions()) == 1
    assert len(journal.trades_on("2026-12-21")) == 2


def test_stop_loss_cooldown_allows_unrelated_underlying_or_direction_and_rejection_does_not_consume_trade_cap(
    tmp_db,
):
    session, report, store, journal, paper, _ = _session_with_report(tmp_db)
    nifty_ce = _opt_row(11, "NIFTY26D2225750CE", "NIFTY", "CE", "2026-12-22", 25750, 65)
    nifty_pe = _opt_row(12, "NIFTY26D2225750PE", "NIFTY", "PE", "2026-12-22", 25750, 65)
    bn_ce = _opt_row(21, "BANKNIFTY26DEC52000CE", "BANKNIFTY", "CE", "2026-12-29", 52000, 30)
    store.replace_all(_index_rows() + [nifty_ce, nifty_pe, bn_ce])

    t1 = datetime(2026, 12, 21, 9, 45, tzinfo=IST)
    session._maybe_enter(
        "2026-12-21",
        report,
        {"NFO:NIFTY26D2225750CE": _orb_bars()},
        {"NFO:NIFTY26D2225750CE": _book(86.0, bid=85.7, ask=86.3, ts=t1)},
        t1,
    )
    assert len(paper.positions()) == 1
    t_sl = datetime(2026, 12, 21, 9, 50, tzinfo=IST)
    row_open = journal.open_trades()[0]
    session._close_position(paper.positions()[0], 79.7, "stop_loss", row_open, now=t_sl)

    # 3 minutes after NIFTY CE stop-loss:
    # 1) BANKNIFTY CE (different underlying) MUST still be eligible
    t2 = datetime(2026, 12, 21, 9, 53, tzinfo=IST)
    session._maybe_enter(
        "2026-12-21",
        report,
        {"NFO:BANKNIFTY26DEC52000CE": _orb_bars(extra_bars=1)},
        {"NFO:BANKNIFTY26DEC52000CE": _book(86.0, bid=85.7, ask=86.3, ts=t2)},
        t2,
    )
    # 2) NIFTY PE (opposite direction) MUST also still be eligible
    session._maybe_enter(
        "2026-12-21",
        report,
        {"NFO:NIFTY26D2225750PE": _orb_bars(extra_bars=2)},
        {
            "NFO:BANKNIFTY26DEC52000CE": _book(86.0, bid=85.7, ask=86.3, ts=t2),
            "NFO:NIFTY26D2225750PE": _book(86.0, bid=85.7, ask=86.3, ts=t2),
        },
        t2,
    )
    assert len(journal.trades_on("2026-12-21")) == 3


# ---------------------------------------------------------------------------
# 6. Instrument master refresh
# ---------------------------------------------------------------------------


def test_instrument_refresh_runs_once_per_session_across_multiple_polls(tmp_db):
    store = InstrumentStore(tmp_db)
    calls = {"n": 0}
    valid_rows = _index_rows() + [
        _opt_row(11, "NIFTY26D2225750CE", "NIFTY", "CE", "2026-12-22", 25750, 65),
        _opt_row(21, "BANKNIFTY26DEC52000CE", "BANKNIFTY", "CE", "2026-12-29", 52000, 30),
    ]

    def fetch():
        calls["n"] += 1
        return valid_rows

    t1 = datetime(2026, 12, 21, 9, 15, tzinfo=IST)
    r1 = store.refresh_if_needed(fetch, today=t1.date(), now=t1)
    assert r1["ok"] and r1["refreshed"] is True
    assert calls["n"] == 1
    assert not store.is_stale(t1.date())
    assert store.refresh_date() == "2026-12-21"

    # Subsequent 30-second polls on the same trading day MUST NOT download again
    for sec in (30, 60, 90, 120):
        rn = store.refresh_if_needed(fetch, today=t1.date(), now=t1 + timedelta(seconds=sec))
        assert rn["ok"] and rn["refreshed"] is False
    assert calls["n"] == 1

    # Next trading session IS detected as stale and triggers a fresh download once
    t_next = datetime(2026, 12, 22, 9, 15, tzinfo=IST)
    assert store.is_stale(t_next.date())
    r_next = store.refresh_if_needed(fetch, today=t_next.date(), now=t_next)
    assert r_next["ok"] and r_next["refreshed"] is True
    assert calls["n"] == 2


def test_failed_or_invalid_instrument_refresh_preserves_last_valid_master_and_rejects_expired_contract(
    tmp_db,
):
    store = InstrumentStore(tmp_db)
    day1 = datetime(2026, 12, 21, 9, 15, tzinfo=IST)
    day2 = datetime(2026, 12, 22, 9, 15, tzinfo=IST)
    rows_day1 = _index_rows() + [
        _opt_row(11, "NIFTY26D2125750CE", "NIFTY", "CE", "2026-12-21", 25750, 65),
        _opt_row(21, "BANKNIFTY26DEC52000CE", "BANKNIFTY", "CE", "2026-12-29", 52000, 30),
    ]
    assert store.refresh_if_needed(lambda: rows_day1, today=day1.date(), now=day1)["ok"]
    assert store.count() == 4

    # 1) Network failure on day 2 preserves last valid master
    res_err = store.refresh_if_needed(
        lambda: (_ for _ in ()).throw(RuntimeError("kite timeout")),
        today=day2.date(),
        now=day2,
    )
    assert not res_err["ok"]
    assert res_err["preserved_previous"] is True
    assert store.count() == 4
    assert store.is_stale(day2.date())

    # 2) Corrupted/invalid payload (zero lot size, missing token, expired) also preserves previous master
    bad_rows = [
        {"exchange": "NFO", "tradingsymbol": "BAD1", "instrument_token": 0, "lot_size": 65, "expiry": "2026-12-29"},
        {"exchange": "NFO", "tradingsymbol": "BAD2", "instrument_token": 99, "lot_size": 0, "expiry": "2026-12-29"},
        {"exchange": "NFO", "tradingsymbol": "EXPIRED", "instrument_token": 100, "lot_size": 65, "expiry": "2026-12-20"},
    ]
    valid_check, errs = validate_instrument_rows(bad_rows, today=day2.date())
    assert valid_check == []
    assert len(errs) == 3

    res_bad = store.refresh_if_needed(
        lambda: bad_rows,
        today=day2.date(),
        now=day2 + timedelta(minutes=20),
        force=True,
    )
    assert not res_bad["ok"]
    assert store.count() == 4

    # 3) Preserved expired contract (2026-12-21 on 2026-12-22) is blocked from trading
    ok_exp, reason_exp, _ = store.validate_contract("NFO:NIFTY26D2125750CE", today=day2.date())
    assert not ok_exp
    assert "expired" in (reason_exp or "")

    # Still-valid contract in preserved master passes validation
    ok_live, _, _ = store.validate_contract("NFO:BANKNIFTY26DEC52000CE", today=day2.date())
    assert ok_live


# ---------------------------------------------------------------------------
# 7. Research & dashboard consistency + Opening-range display fix
# ---------------------------------------------------------------------------


def test_research_and_dashboard_consistency_and_opening_range_timestamps(tmp_db):
    # TechnicalAnalyst must compute opening range from 09:15-09:30 IST, NOT bars[:3] of multi-day history
    prev_day = datetime(2026, 12, 18, 9, 15, tzinfo=IST)
    today_open = datetime(2026, 12, 21, 9, 15, tzinfo=IST)
    multi_day_bars = [
        # Previous day bars with completely different price level (500)
        Bar(prev_day + timedelta(minutes=0), 500, 510, 490, 505, 1000),
        Bar(prev_day + timedelta(minutes=5), 505, 515, 495, 510, 1000),
        Bar(prev_day + timedelta(minutes=10), 510, 520, 500, 515, 1000),
        # Today's real 09:15-09:30 opening range around 100..104
        Bar(today_open + timedelta(minutes=0), 100, 102, 99, 101, 1000),
        Bar(today_open + timedelta(minutes=5), 101, 103, 100, 102, 1000),
        Bar(today_open + timedelta(minutes=10), 102, 104, 101, 103, 1000),
        Bar(today_open + timedelta(minutes=15), 103, 105, 102, 104.5, 1000),
    ]
    tech = TechnicalAnalyst().view("NSE:NIFTY 50", multi_day_bars)
    assert tech.opening_range_high == 104.0
    assert tech.opening_range_low == 99.0

    # Dashboard (/paper) and Research (/research) show the exact same contract, expiry,
    # bid/ask, spread %, regime, strategy, and rejection reason.
    day = "2026-12-21"
    regime = classify_regime(day, 0.8)
    session, report, store, _, _, _ = _session_with_report(tmp_db, day=day, regime=regime)
    row = _opt_row(11, "NIFTY26D2225750CE", "NIFTY", "CE", "2026-12-22", 25750, 65)
    store.replace_all(_index_rows() + [row])
    session._trade_date = day
    now = datetime(2026, 12, 21, 9, 45, tzinfo=IST)
    wide = _book(101.5, bid=100.0, ask=103.0, ts=now)
    session._maybe_enter(
        day,
        report,
        {"NFO:NIFTY26D2225750CE": _orb_bars()},
        {"NFO:NIFTY26D2225750CE": wide},
        now,
    )
    session._sync_decision_context(day, report)

    app = create_app(paper_session=session, start_paper_loop=False)
    client = TestClient(app)
    r_paper = client.get("/paper", auth=("admin", "change-me"))
    r_research = client.get("/research", auth=("admin", "change-me"))
    assert r_paper.status_code == 200
    assert r_research.status_code == 200
    for token in (
        "NFO:NIFTY26D2225750CE",
        "2026-12-22",
        "100.0",
        "103.0",
        "2.96",
        "strong_bull",
        "opening_range_breakout",
        "spread",
    ):
        assert token in r_paper.text, f"missing {token} in /paper"
        assert token in r_research.text, f"missing {token} in /research"
