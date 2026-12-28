"""Session pipeline: setups -> risk -> paper or approval-gated live. Never waits on an LLM."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from trader.clock import get_clock, now_ist
from trader.config import get_settings
from trader.db import audit, get_conn, init_db
from trader.execution.broker import OrderIntent
from trader.execution.kite_executor import KiteExecutor, LiveOrderBlocked
from trader.execution.paper import PaperBroker
from trader.execution.reconciler import Reconciler
from trader.ops.kill_switch import KillSwitch
from trader.risk.engine import OpenRisk, RiskEngine, RiskState
from trader.schemas.cards import RegimeTag
from trader.schemas.proposal import TradeProposal
from trader.strategy.setups import Bar, SetupEngine


class TradingPipeline:
    def __init__(
        self,
        path: Path | None = None,
        paper: PaperBroker | None = None,
        paper_session: Any | None = None,
    ) -> None:
        self.path = path
        init_db(path)
        self.settings = get_settings()
        self.clock = get_clock()
        self.setups = SetupEngine()
        self.risk = RiskEngine()
        self.paper = paper or PaperBroker(self.settings.trading.capital)
        self.paper_session = paper_session
        self.kill = KillSwitch()
        self.reconciler = Reconciler()
        self.live = KiteExecutor()
        self.pending: dict[str, dict] = {}

    def state(self) -> RiskState:
        positions = []
        for pos in self.paper.positions():
            positions.append(
                OpenRisk(
                    instrument=pos.instrument,
                    book=pos.book,
                    side="BUY" if pos.quantity > 0 else "SELL",
                    quantity=abs(pos.quantity),
                    risk_rupees=abs(pos.quantity) * 1.0,
                    notional=abs(pos.quantity) * pos.average_price,
                )
            )
        return RiskState(
            capital=self.settings.trading.capital,
            cash=self.paper.cash,
            realized_pnl_today=self.paper.realized_pnl,
            realized_pnl_week=self.paper.realized_pnl,
            peak_equity=self.settings.trading.capital,
            trades_today=0,
            kill_switch=self.kill.active(),
            halted=self.kill.safe_mode(),
            halt_reason="safe mode" if self.kill.safe_mode() else None,
            open_positions=positions,
        )

    def on_bars(
        self,
        instrument: str,
        bars: list[Bar],
        regime: RegimeTag,
        now: datetime | None = None,
    ) -> list[dict]:
        ts = now_ist(now)
        results = []
        if self.clock.should_flatten_cash(ts) or self.kill.active():
            self.flatten("session flatten or kill switch")
            return [{"action": "flatten"}]
        book = "index_option" if instrument.startswith("NFO:") else "cash_mis"
        for proposal in self.setups.evaluate(instrument, bars, regime, now=ts, book=book):
            results.append(self.handle_proposal(proposal, regime, last_price=bars[-1].close, now=ts))
        return results

    def handle_proposal(
        self,
        proposal: TradeProposal,
        regime: RegimeTag,
        last_price: float | None = None,
        now: datetime | None = None,
        approved: bool = False,
    ) -> dict:
        decision = self.risk.evaluate(
            proposal, self.state(), regime=regime, last_price=last_price, now=now
        )
        self._store_proposal(proposal, decision.action)
        audit("risk_decision", decision.model_dump())
        if decision.action == "reject":
            return {"proposal_id": proposal.proposal_id, "status": "rejected", "reasons": decision.reasons}

        level = self.settings.trading.autonomy_level
        if level in {"L0"}:
            return {"proposal_id": proposal.proposal_id, "status": "research_only"}

        if level == "L1" or not self.settings.trading.live_orders_enabled:
            return self._paper_fill(proposal, decision.quantity)

        if level == "L2" and not approved:
            self.pending[proposal.proposal_id] = {
                "proposal": proposal,
                "quantity": decision.quantity,
                "regime": regime,
            }
            return {"proposal_id": proposal.proposal_id, "status": "awaiting_approval", "quantity": decision.quantity}

        try:
            order_id = self._live_fill(proposal, decision.quantity, approved=True)
            return {"proposal_id": proposal.proposal_id, "status": "live_submitted", "order_id": order_id}
        except LiveOrderBlocked as exc:
            self.kill.enter_safe_mode(str(exc))
            return {"proposal_id": proposal.proposal_id, "status": "blocked", "reasons": [str(exc)]}

    def approve(self, proposal_id: str) -> dict:
        item = self.pending.pop(proposal_id, None)
        if not item:
            return {"status": "missing"}
        return self.handle_proposal(item["proposal"], item["regime"], approved=True)

    def reject(self, proposal_id: str) -> dict:
        self.pending.pop(proposal_id, None)
        audit("proposal_rejected_by_user", {"proposal_id": proposal_id})
        return {"proposal_id": proposal_id, "status": "user_rejected"}

    def flatten(self, reason: str, prices: dict[str, float] | None = None) -> list[str]:
        """Emergency flatten must go through PaperSession so the journal stays in sync."""
        if self.paper_session is None:
            audit(
                "flatten_blocked",
                {
                    "reason": reason,
                    "detail": "paper session required; broker flatten without journal is forbidden",
                },
            )
            return []
        snap = self.paper_session.emergency_flatten(reason, prices=prices)
        closed = [
            str(row.get("instrument"))
            for row in (snap.get("trades") or [])
            if row.get("status") == "closed" and row.get("exit_reason") == reason
        ]
        audit("flatten", {"reason": reason, "orders": closed, "open": snap.get("open_positions")})
        return closed

    def reconcile(self) -> dict:
        result = self.reconciler.compare(self.paper.positions(), self.paper.positions())
        if not result.ok:
            self.kill.enter_safe_mode("reconcile mismatch")
        return {"ok": result.ok, "mismatches": result.mismatches}

    def _paper_fill(self, proposal: TradeProposal, quantity: int) -> dict:
        product = "MIS"
        intent = OrderIntent(
            proposal_id=proposal.proposal_id,
            instrument=proposal.instrument,
            side=proposal.side,
            quantity=quantity,
            price=proposal.entry_price,
            product=product,
            idempotency_key=proposal.proposal_id,
        )
        order_id = self.paper.place(intent, last_price=proposal.entry_price)
        for pos in self.paper.positions():
            if pos.instrument == proposal.instrument:
                pos.stop_loss = proposal.stop_loss
        audit("paper_fill", {"order_id": order_id, "proposal_id": proposal.proposal_id, "qty": quantity})
        return {"proposal_id": proposal.proposal_id, "status": "paper_filled", "order_id": order_id, "quantity": quantity}

    def _live_fill(self, proposal: TradeProposal, quantity: int, approved: bool) -> str:
        intent = OrderIntent(
            proposal_id=proposal.proposal_id,
            instrument=proposal.instrument,
            side=proposal.side,
            quantity=quantity,
            price=proposal.entry_price,
            product="MIS",
            idempotency_key=proposal.proposal_id,
        )
        return self.live.place(intent, approved=approved, tiny_size=True)

    def _store_proposal(self, proposal: TradeProposal, status: str) -> None:
        with get_conn(self.path) as conn:
            conn.execute(
                """
                INSERT INTO proposals (proposal_id, payload, status, created_at) VALUES (?, ?, ?, ?)
                ON CONFLICT(proposal_id) DO UPDATE SET
                    payload=excluded.payload,
                    status=excluded.status,
                    created_at=excluded.created_at
                """,
                (
                    proposal.proposal_id,
                    proposal.model_dump_json(),
                    status,
                    proposal.created_at.isoformat(),
                ),
            )
