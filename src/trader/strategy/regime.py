"""Deterministic regime tag with noise-resistant refresh and afternoon handling."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from trader.config import get_settings
from trader.data.candles import is_bar_complete
from trader.schemas.cards import RegimeTag

log = logging.getLogger(__name__)

BULL_ENTER_PCT = 0.6
BEAR_ENTER_PCT = -0.6
BULL_EXIT_PCT = 0.45
BEAR_EXIT_PCT = -0.45


def classify_regime(
    trade_date: str,
    nifty_change_pct: float | None,
    high_event: bool = False,
    sources: list[str] | None = None,
) -> RegimeTag:
    settings = get_settings()
    sources = sources or ["regime:nifty_change"]
    if high_event:
        return RegimeTag(
            trade_date=trade_date,
            regime="high_event",
            nifty_change_pct=nifty_change_pct,
            notes="High-event day: cash size cut; options only if premium fits budget.",
            sources=sources,
            allowed_cash_sides=["BUY", "SELL"],
            allow_ce=True,
            allow_pe=True,
            size_factor=settings.risk.high_event_size_factor,
            regime_confidence=0.5,
        )
    if nifty_change_pct is None:
        return RegimeTag(
            trade_date=trade_date,
            regime="mixed",
            nifty_change_pct=None,
            notes="Incomplete market data: neutral mixed regime (no directional bias).",
            sources=sources,
            allowed_cash_sides=["BUY", "SELL"],
            allow_ce=True,
            allow_pe=True,
            size_factor=settings.risk.mixed_regime_size_factor,
            regime_confidence=0.0,
        )
    change = float(nifty_change_pct)
    if change >= BULL_ENTER_PCT:
        return RegimeTag(
            trade_date=trade_date,
            regime="strong_bull",
            nifty_change_pct=round(change, 4),
            notes="Strong bull: cash longs and CE only.",
            sources=sources,
            allowed_cash_sides=["BUY"],
            allow_ce=True,
            allow_pe=False,
            size_factor=1.0,
            regime_confidence=0.75,
        )
    if change <= BEAR_ENTER_PCT:
        return RegimeTag(
            trade_date=trade_date,
            regime="strong_bear",
            nifty_change_pct=round(change, 4),
            notes="Strong bear: cash shorts and PE only.",
            sources=sources,
            allowed_cash_sides=["SELL"],
            allow_ce=False,
            allow_pe=True,
            size_factor=1.0,
            regime_confidence=0.75,
        )
    return RegimeTag(
        trade_date=trade_date,
        regime="mixed",
        nifty_change_pct=round(change, 4),
        notes="Mixed regime: both sides allowed at reduced size.",
        sources=sources,
        allowed_cash_sides=["BUY", "SELL"],
        allow_ce=True,
        allow_pe=True,
        size_factor=settings.risk.mixed_regime_size_factor,
        regime_confidence=0.5,
    )


def refresh_regime_from_bars(
    trade_date: str,
    bars: list[Any] | None,
    *,
    current: RegimeTag | None = None,
    high_event: bool = False,
    min_bars: int = 3,
    confirm_bars: int = 2,
    now: datetime | None = None,
) -> tuple[RegimeTag, bool, str]:
    """Deterministically refresh regime from completed candles with noise hysteresis."""
    completed = list(bars or [])
    if now is not None:
        completed = [bar for bar in completed if is_bar_complete(bar.ts, now, 5)]

    if len(completed) < max(min_bars, confirm_bars) or completed[0].open <= 0:
        tag = classify_regime(
            trade_date,
            None,
            high_event=high_event,
            sources=["regime:incomplete_data"],
        )
        changed = current is not None and current.regime != tag.regime
        reason = "incomplete index candles; defaulting to neutral regime"
        if changed:
            log.info(
                "regime_transition from=%s to=%s change_pct=None reason=%s",
                current.regime,
                tag.regime,
                reason,
            )
        return tag, changed, reason

    first_open = float(completed[0].open)
    recent_changes = [
        ((float(bar.close) - first_open) / first_open) * 100.0
        for bar in completed[-confirm_bars:]
    ]
    latest_change = recent_changes[-1]

    if high_event:
        tag = classify_regime(
            trade_date,
            latest_change,
            high_event=True,
            sources=["regime:completed_bars", "regime:high_event"],
        )
        changed = current is not None and current.regime != tag.regime
        return tag, changed, "high_event active"

    bull_confirmed = all(chg >= BULL_ENTER_PCT for chg in recent_changes)
    bear_confirmed = all(chg <= BEAR_ENTER_PCT for chg in recent_changes)

    target: str
    reason: str
    if bull_confirmed:
        target = "strong_bull"
        reason = f"last {confirm_bars} completed candles >= {BULL_ENTER_PCT}%"
    elif bear_confirmed:
        target = "strong_bear"
        reason = f"last {confirm_bars} completed candles <= {BEAR_ENTER_PCT}%"
    elif current is not None and current.regime == "strong_bull":
        if all(chg < BULL_EXIT_PCT for chg in recent_changes):
            target = "mixed"
            reason = f"last {confirm_bars} completed candles < {BULL_EXIT_PCT}% hysteresis"
        else:
            target = "strong_bull"
            reason = "hysteresis retained strong_bull against single-candle noise"
    elif current is not None and current.regime == "strong_bear":
        if all(chg > BEAR_EXIT_PCT for chg in recent_changes):
            target = "mixed"
            reason = f"last {confirm_bars} completed candles > {BEAR_EXIT_PCT}% hysteresis"
        else:
            target = "strong_bear"
            reason = "hysteresis retained strong_bear against single-candle noise"
    else:
        target = "mixed"
        reason = "directional threshold not confirmed across consecutive completed candles"

    settings = get_settings()
    if target == "strong_bull":
        tag = RegimeTag(
            trade_date=trade_date,
            regime="strong_bull",
            nifty_change_pct=round(latest_change, 4),
            notes="Strong bull: cash longs and CE only.",
            sources=["regime:completed_bars"],
            allowed_cash_sides=["BUY"],
            allow_ce=True,
            allow_pe=False,
            size_factor=1.0,
            regime_confidence=0.75,
        )
    elif target == "strong_bear":
        tag = RegimeTag(
            trade_date=trade_date,
            regime="strong_bear",
            nifty_change_pct=round(latest_change, 4),
            notes="Strong bear: cash shorts and PE only.",
            sources=["regime:completed_bars"],
            allowed_cash_sides=["SELL"],
            allow_ce=False,
            allow_pe=True,
            size_factor=1.0,
            regime_confidence=0.75,
        )
    else:
        tag = RegimeTag(
            trade_date=trade_date,
            regime="mixed",
            nifty_change_pct=round(latest_change, 4),
            notes="Mixed regime: both sides allowed at reduced size.",
            sources=["regime:completed_bars"],
            allowed_cash_sides=["BUY", "SELL"],
            allow_ce=True,
            allow_pe=True,
            size_factor=settings.risk.mixed_regime_size_factor,
            regime_confidence=0.5,
        )

    changed = current is not None and current.regime != tag.regime
    if changed:
        log.info(
            "regime_transition from=%s to=%s change_pct=%.4f reason=%s",
            current.regime,
            tag.regime,
            latest_change,
            reason,
        )
    return tag, changed, reason


def effective_option_regime(
    regime: RegimeTag,
    afternoon_plan: dict[str, Any] | None,
    instrument: str,
) -> RegimeTag:
    """Apply active afternoon MTF preference so stale morning CE/PE vetoes cannot block valid afternoon signals."""
    if not afternoon_plan:
        return regime
    key = "banknifty" if "BANKNIFTY" in instrument.upper() else "nifty"
    view = afternoon_plan.get(key) or {}
    prefer = str(view.get("prefer") or "none")
    if prefer == "CE":
        return regime.model_copy(
            update={
                "allow_ce": True,
                "allow_pe": False,
                "notes": f"{regime.notes} Afternoon MTF plan allows CE for {key}.",
            }
        )
    if prefer == "PE":
        return regime.model_copy(
            update={
                "allow_ce": False,
                "allow_pe": True,
                "notes": f"{regime.notes} Afternoon MTF plan allows PE for {key}.",
            }
        )
    return regime.model_copy(
        update={
            "allow_ce": False,
            "allow_pe": False,
            "notes": f"{regime.notes} Afternoon MTF plan has no directional preference for {key}.",
        }
    )
