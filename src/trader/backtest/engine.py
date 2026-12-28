"""Event-driven 5-minute replay with costs, slippage, and no lookahead."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from trader.backtest.costs import apply_slippage, equity_round_trip_cost
from trader.config import get_settings
from trader.risk.engine import RiskEngine, RiskState
from trader.strategy.regime import classify_regime
from trader.strategy.setups import Bar, SetupEngine


@dataclass
class Trade:
    instrument: str
    side: str
    setup: str
    entry_ts: datetime
    exit_ts: datetime
    entry: float
    exit: float
    quantity: int
    pnl: float
    costs: float
    reason: str


@dataclass
class BacktestResult:
    trades: list[Trade] = field(default_factory=list)
    net_pnl: float = 0.0
    expectancy: float = 0.0
    win_rate: float = 0.0
    max_drawdown: float = 0.0
    baseline_orb_pnl: float = 0.0
    cash_flat_pnl: float = 0.0

    def summary(self) -> dict:
        return {
            "trades": len(self.trades),
            "net_pnl": round(self.net_pnl, 2),
            "expectancy": round(self.expectancy, 2),
            "win_rate": round(self.win_rate, 4),
            "max_drawdown": round(self.max_drawdown, 2),
            "baseline_orb_pnl": round(self.baseline_orb_pnl, 2),
            "cash_flat_pnl": 0.0,
        }


class BacktestEngine:
    def __init__(self) -> None:
        self.setups = SetupEngine()
        self.risk = RiskEngine()
        self.settings = get_settings()

    def run_day(
        self,
        instrument: str,
        bars: list[Bar],
        nifty_change_pct: float = 0.0,
        enabled_setups: set[str] | None = None,
    ) -> BacktestResult:
        result = BacktestResult()
        if len(bars) < 6:
            return result
        capital = self.settings.trading.capital
        state = RiskState(capital=capital, cash=capital, peak_equity=capital)
        regime = classify_regime(bars[0].ts.date().isoformat(), nifty_change_pct)
        position = None
        equity_curve = [capital]
        peak = capital

        for i in range(5, len(bars)):
            history = bars[: i + 1]  # current bar close is known; no future bars
            now = history[-1].ts
            last = history[-1]
            if position:
                exit_px = None
                reason = None
                if position["side"] == "BUY":
                    if last.low <= position["stop"]:
                        exit_px, reason = position["stop"], "stop"
                    elif last.high >= position["target"]:
                        exit_px, reason = position["target"], "target"
                else:
                    if last.high >= position["stop"]:
                        exit_px, reason = position["stop"], "stop"
                    elif last.low <= position["target"]:
                        exit_px, reason = position["target"], "target"
                flatten = now.hour > 15 or (now.hour == 15 and now.minute >= 10)
                if flatten and exit_px is None:
                    exit_px, reason = last.close, "flatten"
                if exit_px is not None:
                    side_exit = "SELL" if position["side"] == "BUY" else "BUY"
                    fill = apply_slippage(exit_px, side_exit)
                    qty = position["qty"]
                    if position["side"] == "BUY":
                        gross = (fill - position["entry"]) * qty
                        costs = equity_round_trip_cost(position["entry"] * qty, fill * qty)["total"]
                    else:
                        gross = (position["entry"] - fill) * qty
                        costs = equity_round_trip_cost(fill * qty, position["entry"] * qty)["total"]
                    pnl = gross - costs
                    trade = Trade(
                        instrument=instrument,
                        side=position["side"],
                        setup=position["setup"],
                        entry_ts=position["ts"],
                        exit_ts=now,
                        entry=position["entry"],
                        exit=fill,
                        quantity=qty,
                        pnl=pnl,
                        costs=costs,
                        reason=reason or "exit",
                    )
                    result.trades.append(trade)
                    state.realized_pnl_today += pnl
                    equity_curve.append(capital + state.realized_pnl_today)
                    peak = max(peak, equity_curve[-1])
                    result.max_drawdown = max(result.max_drawdown, peak - equity_curve[-1])
                    position = None
                    state.open_positions = []
                continue

            eval_now = now + timedelta(minutes=5)
            proposals = self.setups.evaluate(instrument, history, regime, now=eval_now)
            for proposal in proposals:
                if enabled_setups is not None and proposal.setup not in enabled_setups:
                    continue
                decision = self.risk.evaluate(
                    proposal, state, regime=regime, last_price=last.close, now=eval_now
                )
                if decision.action == "reject" or decision.quantity <= 0:
                    continue
                fill = apply_slippage(proposal.entry_price, proposal.side)
                position = {
                    "side": proposal.side,
                    "qty": decision.quantity,
                    "entry": fill,
                    "stop": proposal.stop_loss,
                    "target": proposal.target,
                    "setup": proposal.setup,
                    "ts": now,
                }
                break

        pnls = [t.pnl for t in result.trades]
        result.net_pnl = sum(pnls)
        result.expectancy = (sum(pnls) / len(pnls)) if pnls else 0.0
        result.win_rate = (sum(1 for p in pnls if p > 0) / len(pnls)) if pnls else 0.0
        result.baseline_orb_pnl = self._orb_baseline(instrument, bars)
        return result

    def _orb_baseline(self, instrument: str, bars: list[Bar]) -> float:
        if len(bars) < 8:
            return 0.0
        or_high = max(b.high for b in bars[:3])
        entry = None
        for bar in bars[3:]:
            if entry is None and bar.close > or_high:
                entry = bar.close
                qty = 1
                continue
            if entry is not None and (bar.ts.hour > 15 or (bar.ts.hour == 15 and bar.ts.minute >= 10)):
                costs = equity_round_trip_cost(entry, bar.close)["total"]
                return (bar.close - entry) * qty - costs
        return 0.0
