"""Cross-sectional residual signals versus Nifty.

This is the retail-feasible slice of statistical arbitrage: rank names by
return minus the index, then trade continuation or fade. It is not market
making or latency arbitrage.
"""

from __future__ import annotations

from datetime import datetime
from statistics import mean, pstdev

from trader.clock import get_clock, now_ist
from trader.config import get_settings
from trader.schemas.cards import RegimeTag
from trader.schemas.proposal import TradeProposal
from trader.strategy.setups import Bar, SetupEngine, vwap

NIFTY = "NSE:NIFTY 50"


def session_return(bars: list[Bar]) -> float | None:
    if not bars or bars[0].open <= 0:
        return None
    return (bars[-1].close / bars[0].open) - 1.0


class CrossSectionEngine:
    def __init__(self) -> None:
        self.settings = get_settings()
        self.clock = get_clock()
        self._setups = SetupEngine()

    def evaluate(
        self,
        bars_by_symbol: dict[str, list[Bar]],
        regime: RegimeTag,
        now: datetime | None = None,
    ) -> list[TradeProposal]:
        ts = now_ist(now)
        if not self.clock.can_enter(ts):
            return []
        nifty_bars = bars_by_symbol.get(NIFTY) or []
        nifty_ret = session_return(nifty_bars)
        if nifty_ret is None or len(nifty_bars) < self.settings.setups.residual_min_bars:
            return []

        rows: list[tuple[str, list[Bar], float]] = []
        for instrument, bars in bars_by_symbol.items():
            if instrument == NIFTY or instrument.endswith("NIFTY 50") or instrument.endswith("NIFTY BANK"):
                continue
            if not str(instrument).startswith("NSE:"):
                continue
            if len(bars) < self.settings.setups.residual_min_bars:
                continue
            stock_ret = session_return(bars)
            if stock_ret is None:
                continue
            rows.append((instrument, bars, stock_ret - nifty_ret))
        if len(rows) < self.settings.setups.residual_min_names:
            return []

        proposals: list[TradeProposal] = []
        if self.settings.setups.residual_momentum:
            proposals.extend(self._momentum(rows, regime, ts))
        if self.settings.setups.residual_reversion and regime.regime == "mixed":
            proposals.extend(self._reversion(rows, regime, ts))
        return proposals

    def _momentum(
        self,
        rows: list[tuple[str, list[Bar], float]],
        regime: RegimeTag,
        now: datetime,
    ) -> list[TradeProposal]:
        min_residual = self.settings.setups.residual_momentum_min
        proposals: list[TradeProposal] = []
        for instrument, bars, residual in rows:
            last = bars[-1]
            avg_vol = sum(b.volume for b in bars[:-1]) / max(len(bars) - 1, 1)
            if last.volume < avg_vol * 1.1:
                continue
            stock_ret = session_return(bars) or 0.0
            if residual >= min_residual and stock_ret > 0 and "BUY" in regime.allowed_cash_sides:
                proposal = self._cash_proposal(
                    instrument,
                    "BUY",
                    bars,
                    "residual_momentum",
                    (
                        f"{instrument} residual {residual:.2%} vs Nifty with volume confirmation. "
                        "Cross-sectional momentum: leaders tend to keep leading intraday."
                    ),
                    "Residual vs Nifty falls back through zero.",
                    now,
                    0.53 + min(0.10, abs(residual) * 8.0),
                )
                if proposal:
                    proposals.append(proposal)
            elif residual <= -min_residual and stock_ret < 0 and "SELL" in regime.allowed_cash_sides:
                proposal = self._cash_proposal(
                    instrument,
                    "SELL",
                    bars,
                    "residual_momentum",
                    (
                        f"{instrument} residual {residual:.2%} vs Nifty with volume confirmation. "
                        "Cross-sectional momentum: laggards tend to keep lagging intraday."
                    ),
                    "Residual vs Nifty rises back through zero.",
                    now,
                    0.53 + min(0.10, abs(residual) * 8.0),
                )
                if proposal:
                    proposals.append(proposal)
        return proposals

    def _reversion(
        self,
        rows: list[tuple[str, list[Bar], float]],
        regime: RegimeTag,
        now: datetime,
    ) -> list[TradeProposal]:
        residuals = [residual for _, _, residual in rows]
        sigma = pstdev(residuals)
        if sigma <= 1e-9:
            return []
        mu = mean(residuals)
        z_cut = self.settings.setups.residual_reversion_z
        proposals: list[TradeProposal] = []
        for instrument, bars, residual in rows:
            last = bars[-1]
            avg_vol = sum(b.volume for b in bars[:-1]) / max(len(bars) - 1, 1)
            if last.volume > avg_vol * 1.5:
                continue
            z = (residual - mu) / sigma
            level = vwap(bars)
            if level is None:
                continue
            if z >= z_cut and last.close > level and "SELL" in regime.allowed_cash_sides:
                proposal = self._cash_proposal(
                    instrument,
                    "SELL",
                    bars,
                    "residual_reversion",
                    (
                        f"{instrument} residual z-score {z:.2f} vs the watchlist and close is above VWAP. "
                        "Fade the idiosyncratic stretch; this is not a volume breakout."
                    ),
                    "Close makes a new high with expanding volume.",
                    now,
                    0.53,
                )
                if proposal:
                    proposals.append(proposal)
            elif z <= -z_cut and last.close < level and "BUY" in regime.allowed_cash_sides:
                proposal = self._cash_proposal(
                    instrument,
                    "BUY",
                    bars,
                    "residual_reversion",
                    (
                        f"{instrument} residual z-score {z:.2f} vs the watchlist and close is below VWAP. "
                        "Fade the idiosyncratic stretch; this is not a volume breakdown."
                    ),
                    "Close makes a new low with expanding volume.",
                    now,
                    0.53,
                )
                if proposal:
                    proposals.append(proposal)
        return proposals

    def _cash_proposal(
        self,
        instrument: str,
        side: str,
        bars: list[Bar],
        setup: str,
        thesis: str,
        invalidation: str,
        now: datetime,
        confidence: float,
    ) -> TradeProposal | None:
        last = bars[-1]
        level = vwap(bars)
        if side == "BUY":
            swing = min(b.low for b in bars[-3:])
            stop = min(swing, level if level is not None else swing)
            if stop >= last.close:
                stop = last.close * 0.997
            target = last.close + 1.5 * (last.close - stop)
        else:
            swing = max(b.high for b in bars[-3:])
            stop = max(swing, level if level is not None else swing)
            if stop <= last.close:
                stop = last.close * 1.003
            target = last.close - 1.5 * (stop - last.close)
        if side == "BUY" and not (stop < last.close < target):
            return None
        if side == "SELL" and not (target < last.close < stop):
            return None
        return self._setups._proposal(
            instrument,
            "cash_mis",
            side,
            last.close,
            stop,
            target,
            setup,
            thesis,
            invalidation,
            now,
            min(confidence, 0.7),
        )
