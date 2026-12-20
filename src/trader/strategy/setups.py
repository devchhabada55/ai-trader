"""Deterministic intraday setups. LLMs never sit on this path."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Iterable

from trader.clock import get_clock, now_ist
from trader.config import get_settings
from trader.schemas.cards import RegimeTag
from trader.schemas.proposal import TradeProposal


@dataclass
class Bar:
    ts: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float


def vwap(bars: Iterable[Bar]) -> float | None:
    num = 0.0
    den = 0.0
    for bar in bars:
        typical = (bar.high + bar.low + bar.close) / 3.0
        num += typical * bar.volume
        den += bar.volume
    if den <= 0:
        return None
    return num / den


class SetupEngine:
    def __init__(self) -> None:
        self.settings = get_settings()
        self.clock = get_clock()

    def evaluate(
        self,
        instrument: str,
        bars: list[Bar],
        regime: RegimeTag,
        now: datetime | None = None,
        book: str = "cash_mis",
    ) -> list[TradeProposal]:
        ts = now_ist(now)
        if not self.clock.can_enter(ts) or len(bars) < 4:
            return []
        proposals: list[TradeProposal] = []
        if self.settings.setups.opening_range_breakout:
            p = self._opening_range(instrument, bars, regime, ts, book)
            if p:
                proposals.append(p)
        if self.settings.setups.vwap_pullback:
            p = self._vwap_pullback(instrument, bars, regime, ts, book)
            if p:
                proposals.append(p)
        if self.settings.setups.failed_breakout and regime.regime == "mixed":
            p = self._failed_breakout(instrument, bars, regime, ts, book)
            if p:
                proposals.append(p)
        return proposals

    def _proposal(
        self,
        instrument: str,
        book: str,
        side: str,
        entry: float,
        stop: float,
        target: float,
        setup: str,
        thesis: str,
        invalidation: str,
        now: datetime,
        confidence: float,
    ) -> TradeProposal:
        ttl = self.settings.ops.proposal_ttl_seconds
        return TradeProposal(
            instrument=instrument,
            book=book,  # type: ignore[arg-type]
            side=side,  # type: ignore[arg-type]
            entry_price=round(entry, 2),
            stop_loss=round(stop, 2),
            target=round(target, 2),
            thesis=thesis,
            evidence=[f"bars:{instrument}", f"setup:{setup}"],
            invalidation=invalidation,
            confidence=confidence,
            setup=setup,  # type: ignore[arg-type]
            created_at=now,
            expires_at=now + timedelta(seconds=ttl),
        )

    def _side_allowed(self, regime: RegimeTag, side: str, instrument: str) -> bool:
        if instrument.endswith("CE"):
            return regime.allow_ce and side == "BUY"
        if instrument.endswith("PE"):
            return regime.allow_pe and side == "BUY"
        return side in regime.allowed_cash_sides

    def _opening_range(
        self, instrument: str, bars: list[Bar], regime: RegimeTag, now: datetime, book: str
    ) -> TradeProposal | None:
        or_bars = bars[: max(1, self.settings.setups.opening_range_minutes // 5)]
        or_high = max(b.high for b in or_bars)
        or_low = min(b.low for b in or_bars)
        last = bars[-1]
        avg_vol = sum(b.volume for b in bars[:-1]) / max(len(bars) - 1, 1)
        if last.volume < avg_vol * self.settings.setups.volume_confirm_mult:
            return None
        if last.close > or_high and self._side_allowed(regime, "BUY", instrument):
            stop = or_low
            target = last.close + 1.5 * (last.close - stop)
            return self._proposal(
                instrument, book, "BUY", last.close, stop, target,
                "opening_range_breakout",
                f"Close {last.close} broke opening range high {or_high} with volume confirmation.",
                f"Price falls back below opening range high {or_high}.",
                now, 0.55,
            )
        if last.close < or_low and book == "cash_mis" and self._side_allowed(regime, "SELL", instrument):
            stop = or_high
            target = last.close - 1.5 * (stop - last.close)
            return self._proposal(
                instrument, book, "SELL", last.close, stop, target,
                "opening_range_breakout",
                f"Close {last.close} broke opening range low {or_low} with volume confirmation.",
                f"Price reclaims opening range low {or_low}.",
                now, 0.55,
            )
        return None

    def _vwap_pullback(
        self, instrument: str, bars: list[Bar], regime: RegimeTag, now: datetime, book: str
    ) -> TradeProposal | None:
        level = vwap(bars)
        if level is None:
            return None
        last = bars[-1]
        prev = bars[-2]
        if last.close > level and prev.low <= level <= last.close and self._side_allowed(regime, "BUY", instrument):
            stop = min(prev.low, level * 0.997)
            target = last.close + 1.5 * (last.close - stop)
            if stop >= last.close:
                return None
            return self._proposal(
                instrument, book, "BUY", last.close, stop, target,
                "vwap_pullback",
                f"Pullback held VWAP {level:.2f} and closed back above it.",
                f"Close back below VWAP {level:.2f}.",
                now, 0.52,
            )
        if (
            book == "cash_mis"
            and last.close < level
            and prev.high >= level >= last.close
            and self._side_allowed(regime, "SELL", instrument)
        ):
            stop = max(prev.high, level * 1.003)
            target = last.close - 1.5 * (stop - last.close)
            if stop <= last.close:
                return None
            return self._proposal(
                instrument, book, "SELL", last.close, stop, target,
                "vwap_pullback",
                f"Pullback rejected VWAP {level:.2f} and closed back below it.",
                f"Close back above VWAP {level:.2f}.",
                now, 0.52,
            )
        return None

    def _failed_breakout(
        self, instrument: str, bars: list[Bar], regime: RegimeTag, now: datetime, book: str
    ) -> TradeProposal | None:
        window = bars[-6:]
        high = max(b.high for b in window[:-1])
        low = min(b.low for b in window[:-1])
        last = window[-1]
        if last.high > high and last.close < high and book == "cash_mis" and self._side_allowed(regime, "SELL", instrument):
            stop = last.high
            target = last.close - 1.5 * (stop - last.close)
            return self._proposal(
                instrument, book, "SELL", last.close, stop, target,
                "failed_breakout",
                f"Failed breakout above {high}: wick through, close back inside.",
                f"Close above {stop}.",
                now, 0.5,
            )
        if last.low < low and last.close > low and self._side_allowed(regime, "BUY", instrument):
            stop = last.low
            target = last.close + 1.5 * (last.close - stop)
            return self._proposal(
                instrument, book, "BUY", last.close, stop, target,
                "failed_breakout",
                f"Failed breakdown below {low}: wick through, close back inside.",
                f"Close below {stop}.",
                now, 0.5,
            )
        return None
