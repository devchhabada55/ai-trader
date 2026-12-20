"""Approval-gated Kite executor. Live orders stay off until paper is marked clean."""

from __future__ import annotations

import logging
from typing import Any

from trader.config import get_settings
from trader.db import audit
from trader.execution.broker import OrderIntent
from trader.execution.kite_client import KiteGateway
from trader.execution.rate_limit import OrderRateLimiter
from trader.ops.kill_switch import KillSwitch

log = logging.getLogger(__name__)


class LiveOrderBlocked(RuntimeError):
    pass


class KiteExecutor:
    def __init__(self, gateway: KiteGateway | None = None) -> None:
        self.settings = get_settings()
        self.gateway = gateway or KiteGateway()
        self.limiter = OrderRateLimiter()
        self.kill = KillSwitch()
        self._idempotency: dict[str, str] = {}

    def live_allowed(self) -> tuple[bool, str]:
        t = self.settings.trading
        if self.kill.active():
            return False, "kill switch is active"
        if not t.paper_loop_clean:
            return False, "paper loop is not marked clean"
        if not t.live_orders_enabled:
            return False, "LIVE_ORDERS_ENABLED is false"
        if t.autonomy_level not in {"L2", "L3"}:
            return False, f"autonomy {t.autonomy_level} cannot place live orders"
        return True, "ok"

    def place(self, intent: OrderIntent, approved: bool = False, tiny_size: bool = True) -> str:
        ok, reason = self.live_allowed()
        if not ok:
            raise LiveOrderBlocked(reason)
        if self.settings.trading.autonomy_level == "L2" and not approved:
            raise LiveOrderBlocked("L2 requires explicit approval")
        if intent.idempotency_key in self._idempotency:
            return self._idempotency[intent.idempotency_key]
        if not self.limiter.allow():
            raise LiveOrderBlocked("order rate limit")
        qty = intent.quantity
        if tiny_size:
            if intent.instrument.startswith("NFO:"):
                qty = min(qty, self.settings.risk.nifty_lot_size)
            else:
                qty = min(qty, 1)
        exchange, symbol = intent.instrument.split(":", 1)
        variety = "regular"
        order_type = intent.order_type
        params: dict[str, Any] = {
            "variety": variety,
            "exchange": exchange,
            "tradingsymbol": symbol,
            "transaction_type": intent.side,
            "quantity": qty,
            "product": intent.product,
            "order_type": order_type,
            "validity": "DAY",
            "tag": (intent.tag or intent.proposal_id)[:20],
        }
        if order_type == "LIMIT":
            params["price"] = intent.price
        if order_type in {"MARKET", "SL-M"}:
            params["market_protection"] = (
                intent.market_protection
                if intent.market_protection is not None
                else self.settings.kite.market_protection
            )
        order_id = self.gateway.place_order(**params)
        self._idempotency[intent.idempotency_key] = order_id
        audit("live_order", {"order_id": order_id, "instrument": intent.instrument, "qty": qty})
        log.info("Live order placed %s %s qty=%s", order_id, intent.instrument, qty)
        return order_id

    def cancel(self, order_id: str) -> None:
        self.gateway.cancel_order(order_id)

    def flatten_mis(self) -> list[str]:
        positions = self.gateway.positions()
        ids: list[str] = []
        for bucket in ("net", "day"):
            for pos in positions.get(bucket) or []:
                qty = int(pos.get("quantity") or 0)
                product = pos.get("product")
                if qty == 0 or product not in {"MIS", "NRML"}:
                    continue
                side = "SELL" if qty > 0 else "BUY"
                intent = OrderIntent(
                    proposal_id="flatten",
                    instrument=f"{pos['exchange']}:{pos['tradingsymbol']}",
                    side=side,
                    quantity=abs(qty),
                    price=float(pos.get("last_price") or 0),
                    product=product,
                    order_type="MARKET",
                    market_protection=self.settings.kite.market_protection,
                    idempotency_key=f"flatten-{pos['tradingsymbol']}-{qty}",
                )
                try:
                    ids.append(self.place(intent, approved=True, tiny_size=False))
                except LiveOrderBlocked as exc:
                    log.error("Flatten blocked: %s", exc)
        return ids
