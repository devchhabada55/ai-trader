"""Paper broker with costs, slippage, and idempotent order keys."""

from __future__ import annotations

import logging
from datetime import datetime
from uuid import uuid4

from trader.backtest.costs import apply_slippage, equity_round_trip_cost, option_round_trip_cost
from trader.clock import now_ist
from trader.execution.broker import Fill, OrderIntent, Position

log = logging.getLogger(__name__)


class PaperBroker:
    def __init__(self, cash: float) -> None:
        self.cash = cash
        self._orders: dict[str, dict] = {}
        self._idempotency: dict[str, str] = {}
        self._positions: dict[str, Position] = {}
        self.fills: list[Fill] = []
        self.realized_pnl = 0.0

    def place(
        self,
        intent: OrderIntent,
        last_price: float | None = None,
        *,
        apply_fill_slippage: bool = True,
    ) -> str:
        if intent.idempotency_key in self._idempotency:
            return self._idempotency[intent.idempotency_key]
        order_id = f"paper-{uuid4()}"
        raw = float(last_price or intent.price)
        px = apply_slippage(raw, intent.side) if apply_fill_slippage else raw
        fill = Fill(
            fill_id=str(uuid4()),
            order_id=order_id,
            instrument=intent.instrument,
            side=intent.side,
            quantity=intent.quantity,
            price=px,
            ts=now_ist(),
        )
        self._apply_fill(fill, intent.product, intent.proposal_id)
        self._orders[order_id] = {
            "order_id": order_id,
            "status": "COMPLETE",
            "intent": intent,
            "fill": fill,
        }
        self._idempotency[intent.idempotency_key] = order_id
        self.fills.append(fill)
        return order_id

    def _apply_fill(self, fill: Fill, product: str, proposal_id: str) -> None:
        signed = fill.quantity if fill.side == "BUY" else -fill.quantity
        pos = self._positions.get(fill.instrument)
        book = "index_option" if fill.instrument.startswith("NFO:") else "cash_mis"
        self.cash -= signed * fill.price
        if pos is None:
            self._positions[fill.instrument] = Position(
                instrument=fill.instrument,
                quantity=signed,
                average_price=fill.price,
                product=product,
                book=book,
                proposal_id=proposal_id,
            )
            return
        reducing = pos.quantity != 0 and (pos.quantity > 0 > signed or pos.quantity < 0 < signed)
        if reducing:
            closed = min(abs(pos.quantity), abs(signed))
            direction = 1 if pos.quantity > 0 else -1
            pnl = (fill.price - pos.average_price) * closed * direction
            buy_value = pos.average_price * closed if direction > 0 else fill.price * closed
            sell_value = fill.price * closed if direction > 0 else pos.average_price * closed
            costs = (
                option_round_trip_cost(buy_value, sell_value)
                if book == "index_option"
                else equity_round_trip_cost(buy_value, sell_value)
            )
            self.realized_pnl += pnl - costs["total"]
            self.cash -= costs["total"]
        new_qty = pos.quantity + signed
        if new_qty == 0:
            self._positions.pop(fill.instrument, None)
        else:
            pos.quantity = new_qty
            if not reducing:
                pos.average_price = fill.price

    def cancel(self, order_id: str) -> None:
        order = self._orders.get(order_id)
        if order and order["status"] not in {"COMPLETE", "CANCELLED"}:
            order["status"] = "CANCELLED"

    def positions(self) -> list[Position]:
        return list(self._positions.values())

    def orders(self) -> list[dict]:
        return list(self._orders.values())

    def flatten_all(self, prices: dict[str, float] | None = None) -> list[str]:
        ids = []
        for pos in list(self._positions.values()):
            side = "SELL" if pos.quantity > 0 else "BUY"
            px = (prices or {}).get(pos.instrument)
            if px is None:
                log.warning(
                    "paper_flatten_blocked instrument=%s reason=missing_exit_price",
                    pos.instrument,
                )
                continue
            intent = OrderIntent(
                proposal_id=pos.proposal_id or "flatten",
                instrument=pos.instrument,
                side=side,
                quantity=abs(pos.quantity),
                price=px,
                product=pos.product,
                idempotency_key=f"flatten-{pos.instrument}-{now_ist().isoformat()}",
            )
            ids.append(self.place(intent, last_price=px))
        return ids

    def mark_to_market(self, prices: dict[str, float]) -> float:
        mtm = 0.0
        for pos in self._positions.values():
            last = prices.get(pos.instrument)
            if last is None:
                raise ValueError(f"missing mark price for {pos.instrument}")
            mtm += (last - pos.average_price) * pos.quantity
        return mtm

    def reset(self, cash: float) -> None:
        self.cash = cash
        self._orders.clear()
        self._idempotency.clear()
        self._positions.clear()
        self.fills.clear()
        self.realized_pnl = 0.0

    def restore_open_position(
        self,
        *,
        trade_id: str,
        instrument: str,
        side: str,
        quantity: int,
        entry: float,
        stop_loss: float,
        target: float,
    ) -> None:
        intent = OrderIntent(
            proposal_id=trade_id,
            instrument=instrument,
            side=side,
            quantity=abs(quantity),
            price=entry,
            product="MIS",
            idempotency_key=f"restore-{trade_id}",
        )
        self.place(intent, last_price=entry, apply_fill_slippage=False)
        for pos in self._positions.values():
            if pos.instrument == instrument:
                pos.average_price = entry
                pos.stop_loss = stop_loss
                pos.target = target
                pos.proposal_id = trade_id
