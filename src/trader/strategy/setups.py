"""Deterministic intraday setups. Morning chase; afternoon entries still need a live setup."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Iterable

from trader.clock import get_clock, now_ist
from trader.config import get_settings
from trader.data.candles import bar_start, is_bar_complete
from trader.db import audit
from trader.schemas.cards import RegimeTag
from trader.schemas.proposal import TradeProposal

OPENING_RANGE_STARTS = ((9, 15), (9, 20), (9, 25))


def opening_range_bars(
    bars: list[Bar],
    minutes: int = 15,
    session_day=None,
) -> tuple[list[Bar] | None, list[str]]:
    """Return exact 09:15-09:30 IST opening-range bars or the list of missing HH:MM slots."""
    wanted = max(minutes // 5, 1)
    starts = OPENING_RANGE_STARTS[:wanted]
    if session_day is None and bars:
        session_day = bar_start(bars[-1].ts).date()
    found: dict[tuple[int, int], Bar] = {}
    for bar in bars:
        local = bar_start(bar.ts)
        if session_day is not None and local.date() != session_day:
            continue
        key = (local.hour, local.minute)
        if key in starts:
            found[key] = bar
    missing = [f"{hour:02d}:{minute:02d}" for hour, minute in starts if (hour, minute) not in found]
    if missing:
        return None, missing
    return [found[key] for key in starts], []


@dataclass
class Bar:
    ts: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass
class UnderlyingSignal:
    setup: str
    direction: str
    thesis: str
    invalidation: str
    confidence: float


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
        if str(instrument).startswith("NFO:"):
            symbol = str(instrument).split(":", 1)[-1]
            if "FUT" in symbol or not (symbol.endswith("CE") or symbol.endswith("PE")):
                return []
            book = "index_option"
        bars = [bar for bar in bars if is_bar_complete(bar.ts, ts, 5)]
        if not self.clock.can_enter(ts) or len(bars) < 4:
            return []
        afternoon = self.clock.is_afternoon(ts)
        proposals: list[TradeProposal] = []
        if self.settings.setups.opening_range_breakout:
            p = self._opening_range(instrument, bars, regime, ts, book)
            if p:
                proposals.append(p)
        if self.settings.setups.momentum_chase:
            p = self._momentum_chase(instrument, bars, regime, ts, book)
            if p:
                proposals.append(p)
        if self.settings.setups.vwap_pullback:
            p = self._vwap_pullback(instrument, bars, regime, ts, book)
            if p:
                proposals.append(p)
        if afternoon and self.settings.setups.failed_breakout and regime.regime == "mixed":
            p = self._failed_breakout(instrument, bars, regime, ts, book)
            if p:
                proposals.append(p)
        return proposals

    def evaluate_underlying(
        self,
        spot: str,
        bars: list[Bar],
        regime: RegimeTag,
        now: datetime | None = None,
        vwap_bars: list[Bar] | None = None,
    ) -> list[UnderlyingSignal]:
        """Read Nifty or Bank Nifty candles and return CE/PE directions."""
        ts = now_ist(now)
        bars = [bar for bar in bars if is_bar_complete(bar.ts, ts, 5)]
        if not self.clock.can_enter(ts) or len(bars) < 4:
            return []
        volume_bars = vwap_bars if vwap_bars and sum(bar.volume for bar in bars) <= 0 else bars
        level = vwap(vwap_bars) if vwap_bars else vwap(bars)
        signals: list[UnderlyingSignal] = []
        if self.settings.setups.opening_range_breakout:
            signal = self._underlying_opening_range(spot, bars, regime, ts, volume_bars)
            if signal:
                signals.append(signal)
        if self.settings.setups.momentum_chase:
            signal = self._underlying_momentum(bars, regime, volume_bars, level)
            if signal:
                signals.append(signal)
        if self.settings.setups.vwap_pullback:
            signal = self._underlying_vwap_pullback(bars, regime, level)
            if signal:
                signals.append(signal)
        if self.clock.is_afternoon(ts) and self.settings.setups.failed_breakout and regime.regime == "mixed":
            signal = self._underlying_failed_breakout(bars, regime)
            if signal:
                signals.append(signal)
        return signals

    def option_proposal(
        self,
        instrument: str,
        entry: float,
        signal: UnderlyingSignal,
        spot: str,
        now: datetime,
    ) -> TradeProposal:
        proposal = self._proposal(
            instrument,
            "index_option",
            "BUY",
            entry,
            entry,
            entry,
            signal.setup,
            signal.thesis,
            signal.invalidation,
            now,
            signal.confidence,
        )
        return proposal.model_copy(update={"evidence": [f"bars:{spot}", f"setup:{signal.setup}"]})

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
        if book == "index_option" and side == "BUY":
            stop_pct = self.settings.paper.option_stop_pct / 100.0
            target_pct = self.settings.paper.option_target_pct / 100.0
            stop = entry * (1.0 - stop_pct)
            target = entry * (1.0 + target_pct)
            invalidation = (
                f"Premium falls {self.settings.paper.option_stop_pct:.0f}% from entry {round(entry, 2)}."
            )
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
        or_bars = self._opening_range_bars(instrument, bars, now)
        if or_bars is None:
            return None
        or_high = max(b.high for b in or_bars)
        or_low = min(b.low for b in or_bars)
        last = bars[-1]
        if bar_start(last.ts).time() < time(9, 30):
            return None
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

    def _opening_range_bars(
        self, instrument: str, bars: list[Bar], now: datetime
    ) -> list[Bar] | None:
        selected, missing = opening_range_bars(
            bars,
            minutes=self.settings.setups.opening_range_minutes,
            session_day=now_ist(now).date(),
        )
        if missing or selected is None:
            reason = "missing opening-range candles: " + ", ".join(missing)
            audit("setup_rejected", {"instrument": instrument, "setup": "opening_range_breakout", "reason": reason})
            return None
        return selected

    def _momentum_chase(
        self, instrument: str, bars: list[Bar], regime: RegimeTag, now: datetime, book: str
    ) -> TradeProposal | None:
        if book != "index_option" or len(bars) < 5:
            return None
        last = bars[-1]
        prev = bars[-4:-1]
        if not (prev[0].close < prev[1].close < prev[2].close < last.close):
            return None
        level = vwap(bars)
        if level is None or last.close <= level:
            return None
        avg_vol = sum(b.volume for b in bars[:-1]) / max(len(bars) - 1, 1)
        if last.volume < avg_vol * self.settings.setups.volume_confirm_mult:
            return None
        if last.close < max(b.high for b in bars[:-1]) * 0.998:
            return None
        if not self._side_allowed(regime, "BUY", instrument):
            return None
        stop = min(b.low for b in bars[-3:])
        target = last.close + 1.5 * (last.close - stop)
        return self._proposal(
            instrument, book, "BUY", last.close, stop, target,
            "momentum_chase",
            f"Morning momentum chase: premium closed higher for 4 bars above VWAP {level:.2f} with volume.",
            f"Premium loses VWAP {level:.2f} or the 5% option stop.",
            now, 0.56,
        )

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

    def _volume_confirmed(self, bars: list[Bar]) -> bool:
        if len(bars) < 2:
            return False
        avg_vol = sum(bar.volume for bar in bars[:-1]) / max(len(bars) - 1, 1)
        if avg_vol <= 0:
            return True
        return bars[-1].volume >= avg_vol * self.settings.setups.volume_confirm_mult

    def _underlying_opening_range(
        self,
        spot: str,
        bars: list[Bar],
        regime: RegimeTag,
        now: datetime,
        volume_bars: list[Bar],
    ) -> UnderlyingSignal | None:
        or_bars = self._opening_range_bars(spot, bars, now)
        if or_bars is None:
            return None
        or_high = max(bar.high for bar in or_bars)
        or_low = min(bar.low for bar in or_bars)
        last = bars[-1]
        if bar_start(last.ts).time() < time(9, 30):
            return None
        if not self._volume_confirmed(volume_bars):
            return None
        if last.close > or_high and regime.allow_ce:
            return UnderlyingSignal(
                "opening_range_breakout",
                "CE",
                f"{spot} close {last.close} broke opening range high {or_high} with volume confirmation.",
                f"{spot} falls back below opening range high {or_high}.",
                0.55,
            )
        if last.close < or_low and regime.allow_pe:
            return UnderlyingSignal(
                "opening_range_breakout",
                "PE",
                f"{spot} close {last.close} broke opening range low {or_low} with volume confirmation.",
                f"{spot} reclaims opening range low {or_low}.",
                0.55,
            )
        return None

    def _underlying_momentum(
        self,
        bars: list[Bar],
        regime: RegimeTag,
        volume_bars: list[Bar],
        level: float | None,
    ) -> UnderlyingSignal | None:
        if len(bars) < 5 or not self._volume_confirmed(volume_bars):
            return None
        last = bars[-1]
        prev = bars[-4:-1]
        rising = prev[0].close < prev[1].close < prev[2].close < last.close
        falling = prev[0].close > prev[1].close > prev[2].close > last.close
        if rising and regime.allow_ce:
            if level is not None and last.close <= level:
                return None
            if last.close < max(bar.high for bar in bars[:-1]) * 0.998:
                return None
            vwap_note = f" above VWAP {level:.2f}" if level is not None else ""
            return UnderlyingSignal(
                "momentum_chase",
                "CE",
                f"Index closed higher for 4 bars{vwap_note} with volume.",
                "Index loses the morning momentum low or VWAP.",
                0.56,
            )
        if falling and regime.allow_pe:
            if level is not None and last.close >= level:
                return None
            if last.close > min(bar.low for bar in bars[:-1]) * 1.002:
                return None
            vwap_note = f" below VWAP {level:.2f}" if level is not None else ""
            return UnderlyingSignal(
                "momentum_chase",
                "PE",
                f"Index closed lower for 4 bars{vwap_note} with volume.",
                "Index reclaims the morning momentum high or VWAP.",
                0.56,
            )
        return None

    def _underlying_vwap_pullback(
        self,
        bars: list[Bar],
        regime: RegimeTag,
        level: float | None,
    ) -> UnderlyingSignal | None:
        if level is None or len(bars) < 2:
            return None
        last = bars[-1]
        prev = bars[-2]
        if last.close > level and prev.low <= level <= last.close and regime.allow_ce:
            return UnderlyingSignal(
                "vwap_pullback",
                "CE",
                f"Index pullback held VWAP {level:.2f} and closed back above it.",
                f"Index close back below VWAP {level:.2f}.",
                0.52,
            )
        if last.close < level and prev.high >= level >= last.close and regime.allow_pe:
            return UnderlyingSignal(
                "vwap_pullback",
                "PE",
                f"Index pullback rejected VWAP {level:.2f} and closed back below it.",
                f"Index close back above VWAP {level:.2f}.",
                0.52,
            )
        return None

    def _underlying_failed_breakout(
        self,
        bars: list[Bar],
        regime: RegimeTag,
    ) -> UnderlyingSignal | None:
        if len(bars) < 6:
            return None
        window = bars[-6:]
        high = max(bar.high for bar in window[:-1])
        low = min(bar.low for bar in window[:-1])
        last = window[-1]
        if last.high > high and last.close < high and regime.allow_pe:
            return UnderlyingSignal(
                "failed_breakout",
                "PE",
                f"Failed index breakout above {high}: wick through, close back inside.",
                f"Index close above {last.high}.",
                0.5,
            )
        if last.low < low and last.close > low and regime.allow_ce:
            return UnderlyingSignal(
                "failed_breakout",
                "CE",
                f"Failed index breakdown below {low}: wick through, close back inside.",
                f"Index close below {last.low}.",
                0.5,
            )
        return None
