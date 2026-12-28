from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

RegimeName = Literal["strong_bull", "strong_bear", "mixed", "high_event"]


class WatchlistItem(BaseModel):
    instrument: str
    reason: str
    avg_daily_value: float | None = None
    excluded: bool = False
    exclude_reason: str | None = None


class Watchlist(BaseModel):
    trade_date: str
    items: list[WatchlistItem]
    sources: list[str]


class TechnicalView(BaseModel):
    instrument: str
    trend: Literal["up", "down", "range"]
    vwap: float | None = None
    opening_range_high: float | None = None
    opening_range_low: float | None = None
    last_price: float
    volume_ratio: float | None = None
    notes: str
    sources: list[str]


class EventCard(BaseModel):
    card_id: str
    headline: str
    instruments: list[str]
    materiality: Literal["noise", "low", "material"]
    direction: Literal["bullish", "bearish", "unclear"]
    priced_in: bool
    confidence: float = Field(ge=0.0, le=1.0)
    sources: list[str]
    window: str
    created_at: datetime


class RegimeTag(BaseModel):
    trade_date: str
    regime: RegimeName
    nifty_change_pct: float | None = None
    notes: str
    sources: list[str]
    allowed_cash_sides: list[str]
    allow_ce: bool
    allow_pe: bool
    size_factor: float
    regime_confidence: float | None = None
