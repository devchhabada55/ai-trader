from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol
from uuid import uuid4


@dataclass
class OrderIntent:
    proposal_id: str
    instrument: str
    side: str
    quantity: int
    price: float
    product: str
    order_type: str = "LIMIT"
    tag: str = ""
    idempotency_key: str = field(default_factory=lambda: str(uuid4()))
    market_protection: int | None = None


@dataclass
class Fill:
    fill_id: str
    order_id: str
    instrument: str
    side: str
    quantity: int
    price: float
    ts: datetime


@dataclass
class Position:
    instrument: str
    quantity: int
    average_price: float
    product: str
    book: str
    stop_loss: float | None = None
    target: float | None = None
    proposal_id: str | None = None


class Broker(Protocol):
    def place(self, intent: OrderIntent) -> str: ...
    def cancel(self, order_id: str) -> None: ...
    def positions(self) -> list[Position]: ...
    def orders(self) -> list[dict]: ...
    def flatten_all(self) -> list[str]: ...
