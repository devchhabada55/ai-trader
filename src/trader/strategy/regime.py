"""Deterministic regime tag from Nifty change and event flags."""

from __future__ import annotations

from trader.config import get_settings
from trader.schemas.cards import RegimeTag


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
        )
    change = nifty_change_pct or 0.0
    if change >= 0.6:
        return RegimeTag(
            trade_date=trade_date,
            regime="strong_bull",
            nifty_change_pct=change,
            notes="Strong bull: cash longs and CE only.",
            sources=sources,
            allowed_cash_sides=["BUY"],
            allow_ce=True,
            allow_pe=False,
            size_factor=1.0,
        )
    if change <= -0.6:
        return RegimeTag(
            trade_date=trade_date,
            regime="strong_bear",
            nifty_change_pct=change,
            notes="Strong bear: cash shorts and PE only.",
            sources=sources,
            allowed_cash_sides=["SELL"],
            allow_ce=False,
            allow_pe=True,
            size_factor=1.0,
        )
    return RegimeTag(
        trade_date=trade_date,
        regime="mixed",
        nifty_change_pct=change,
        notes="Mixed regime: both sides allowed at reduced size.",
        sources=sources,
        allowed_cash_sides=["BUY", "SELL"],
        allow_ce=True,
        allow_pe=True,
        size_factor=settings.risk.mixed_regime_size_factor,
    )
