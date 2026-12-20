"""Compare internal paper/live state with broker positions and orders."""

from __future__ import annotations

from dataclasses import dataclass

from trader.execution.broker import Position


@dataclass
class ReconcileResult:
    ok: bool
    mismatches: list[str]


class Reconciler:
    def compare(
        self,
        internal: list[Position],
        broker_positions: list[Position],
        unknown_orders: list[str] | None = None,
    ) -> ReconcileResult:
        mismatches: list[str] = []
        left = {p.instrument: p.quantity for p in internal}
        right = {p.instrument: p.quantity for p in broker_positions}
        symbols = set(left) | set(right)
        for symbol in sorted(symbols):
            if left.get(symbol, 0) != right.get(symbol, 0):
                mismatches.append(
                    f"{symbol}: internal {left.get(symbol, 0)} vs broker {right.get(symbol, 0)}"
                )
        for order_id in unknown_orders or []:
            mismatches.append(f"unknown broker order {order_id}")
        return ReconcileResult(ok=not mismatches, mismatches=mismatches)
