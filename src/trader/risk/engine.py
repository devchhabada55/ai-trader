"""Deterministic risk engine. Agents never choose quantity."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from trader.clock import get_clock, now_ist
from trader.config import get_settings
from trader.schemas.cards import RegimeTag
from trader.schemas.proposal import RiskDecision, TradeProposal


@dataclass
class OpenRisk:
    instrument: str
    book: str
    side: str
    quantity: int
    risk_rupees: float
    notional: float


@dataclass
class RiskState:
    capital: float
    cash: float
    realized_pnl_today: float = 0.0
    realized_pnl_week: float = 0.0
    peak_equity: float = 0.0
    halted: bool = False
    halt_reason: str | None = None
    kill_switch: bool = False
    open_positions: list[OpenRisk] = field(default_factory=list)
    excluded_symbols: set[str] = field(default_factory=set)
    trades_today: int = 0

    def equity(self) -> float:
        return self.capital + self.realized_pnl_today


class RiskEngine:
    def __init__(self) -> None:
        self.settings = get_settings()
        self.clock = get_clock()

    def evaluate(
        self,
        proposal: TradeProposal,
        state: RiskState,
        regime: RegimeTag | None = None,
        last_price: float | None = None,
        avg_volume: float | None = None,
        option_lot: int | None = None,
        now: datetime | None = None,
    ) -> RiskDecision:
        reasons: list[str] = []
        ts = now_ist(now)
        cfg = self.settings.risk

        if state.kill_switch:
            return self._reject(proposal, ["kill switch is active"])
        if state.halted:
            return self._reject(proposal, [state.halt_reason or "trading halted"])
        if proposal.expires_at <= ts:
            return self._reject(proposal, ["proposal expired"])
        if not self.clock.can_enter(ts):
            return self._reject(proposal, ["outside allowed entry window"])
        if proposal.instrument in state.excluded_symbols:
            return self._reject(proposal, ["instrument excluded by universe filters"])

        daily_limit = state.capital * cfg.daily_loss_pct / 100.0
        if state.realized_pnl_today <= -daily_limit:
            return self._reject(proposal, ["daily loss limit reached"])
        if cfg.weekly_halt_enabled:
            weekly_limit = state.capital * cfg.weekly_loss_pct / 100.0
            if state.realized_pnl_week <= -weekly_limit:
                return self._reject(proposal, ["weekly loss halt"])
        max_trades = self.settings.paper.max_trades_per_day
        if state.trades_today >= max_trades:
            return self._reject(proposal, [f"daily trade cap reached ({max_trades})"])
        peak = state.peak_equity or state.capital
        dd = (peak - state.equity()) / peak * 100.0 if peak else 0.0
        if dd >= cfg.peak_drawdown_pct:
            return self._reject(proposal, ["peak drawdown halt"])

        if last_price is not None:
            band_pct = 0.02 if proposal.book == "index_option" else 0.004
            band = proposal.entry_price * band_pct
            if abs(last_price - proposal.entry_price) > max(band, 0.05):
                reasons.append("price moved outside tolerance of proposal")

        if regime:
            if proposal.book == "cash_mis" and proposal.side not in regime.allowed_cash_sides:
                reasons.append(f"side {proposal.side} blocked by regime {regime.regime}")
            if proposal.instrument.endswith("CE") and not regime.allow_ce:
                reasons.append("CE blocked by regime")
            if proposal.instrument.endswith("PE") and not regime.allow_pe:
                reasons.append("PE blocked by regime")

        if reasons:
            return self._reject(proposal, reasons)

        size_factor = regime.size_factor if regime else 1.0
        if proposal.book == "cash_mis":
            return self._size_cash(proposal, state, size_factor, avg_volume)
        return self._size_option(proposal, state, size_factor, option_lot)

    def _size_cash(
        self,
        proposal: TradeProposal,
        state: RiskState,
        size_factor: float,
        avg_volume: float | None,
    ) -> RiskDecision:
        cfg = self.settings.risk
        cash_positions = [p for p in state.open_positions if p.book == "cash_mis"]
        if len(cash_positions) >= cfg.cash_max_positions:
            return self._reject(proposal, ["max cash positions reached"])
        stop_dist = abs(proposal.entry_price - proposal.stop_loss)
        if stop_dist <= 0:
            return self._reject(proposal, ["invalid stop distance"])
        risk_budget = state.capital * cfg.cash_risk_pct / 100.0 * size_factor
        qty = int(risk_budget // stop_dist)
        max_notional = state.capital * cfg.cash_max_notional_pct / 100.0 * cfg.cash_notional_leverage
        if proposal.entry_price > 0:
            qty = min(qty, int(max_notional // proposal.entry_price))
        deployed = sum(p.notional for p in cash_positions)
        remaining_1x = max(state.capital * cfg.cash_notional_leverage - deployed, 0)
        qty = min(qty, int(remaining_1x // proposal.entry_price)) if proposal.entry_price else 0
        if avg_volume:
            qty = min(qty, int(avg_volume * cfg.max_order_volume_pct / 100.0))
        qty = self._apply_combined_cap(proposal, state, qty, stop_dist)
        if qty <= 0:
            return self._reject(proposal, ["sized quantity is zero after limits"])
        risk_rupees = qty * stop_dist
        notional = qty * proposal.entry_price
        action = "approve" if qty == int(risk_budget // stop_dist) else "resize"
        return RiskDecision(
            proposal_id=proposal.proposal_id,
            action=action,
            quantity=qty,
            reasons=["sized from capital and stop distance"] if action == "approve" else ["resized to limits"],
            risk_rupees=risk_rupees,
            notional=notional,
        )

    def _size_option(
        self,
        proposal: TradeProposal,
        state: RiskState,
        size_factor: float,
        option_lot: int | None,
    ) -> RiskDecision:
        cfg = self.settings.risk
        option_positions = [p for p in state.open_positions if p.book == "index_option"]
        if len(option_positions) >= cfg.option_max_positions:
            return self._reject(proposal, ["max option positions reached"])
        lot = option_lot or cfg.nifty_lot_size
        premium = proposal.entry_price * lot * cfg.option_max_lots
        max_outlay = state.capital * cfg.option_max_premium_pct / 100.0
        if premium > max_outlay:
            return self._reject(proposal, ["1 lot premium exceeds option budget"])
        if premium > state.cash:
            return self._reject(proposal, ["insufficient cash for option premium"])
        stop_dist = abs(proposal.entry_price - proposal.stop_loss)
        risk_rupees = min(premium, stop_dist * lot)
        used = sum(p.risk_rupees for p in state.open_positions)
        if used + risk_rupees > max_outlay + 1e-6:
            return self._reject(proposal, ["option risk exceeds defined-risk budget"])
        return RiskDecision(
            proposal_id=proposal.proposal_id,
            action="approve",
            quantity=lot,
            reasons=["defined-risk option buy: max loss is premium, quantity is 1 lot"],
            risk_rupees=risk_rupees,
            notional=premium,
        )

    def _apply_combined_cap(
        self, proposal: TradeProposal, state: RiskState, qty: int, stop_dist: float
    ) -> int:
        cap = state.capital * self.settings.risk.combined_open_risk_pct / 100.0
        used = sum(p.risk_rupees for p in state.open_positions)
        remaining = max(cap - used, 0)
        if stop_dist <= 0:
            return 0
        return min(qty, int(remaining // stop_dist))

    def _combined_ok(self, state: RiskState, extra: float) -> bool:
        cap = state.capital * self.settings.risk.combined_open_risk_pct / 100.0
        used = sum(p.risk_rupees for p in state.open_positions)
        return used + extra <= cap + 1e-6

    def _reject(self, proposal: TradeProposal, reasons: list[str]) -> RiskDecision:
        return RiskDecision(
            proposal_id=proposal.proposal_id,
            action="reject",
            quantity=0,
            reasons=reasons,
        )
