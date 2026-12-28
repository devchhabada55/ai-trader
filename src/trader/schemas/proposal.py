"""Typed proposal: the only object the executor accepts."""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, Field, field_validator, model_validator

Book = Literal["cash_mis", "index_option"]
Side = Literal["BUY", "SELL"]
Horizon = Literal["intraday"]
SetupName = Literal[
    "opening_range_breakout",
    "vwap_pullback",
    "failed_breakout",
    "residual_momentum",
    "residual_reversion",
    "momentum_chase",
]


class TradeProposal(BaseModel):
    proposal_id: str = Field(default_factory=lambda: str(uuid4()))
    instrument: str
    book: Book
    side: Side
    entry_type: Literal["LIMIT"] = "LIMIT"
    entry_price: float
    stop_loss: float
    target: float
    horizon: Horizon = "intraday"
    thesis: str
    evidence: list[str]
    invalidation: str
    confidence: float = Field(ge=0.0, le=1.0)
    setup: SetupName
    created_at: datetime
    expires_at: datetime
    quantity: int | None = None

    @field_validator("instrument")
    @classmethod
    def instrument_format(cls, value: str) -> str:
        if ":" not in value:
            raise ValueError("instrument must be EXCHANGE:SYMBOL")
        return value

    @field_validator("thesis", "invalidation")
    @classmethod
    def non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("thesis and invalidation are required")
        return value.strip()

    @model_validator(mode="after")
    def validate_book_rules(self) -> TradeProposal:
        exchange, symbol = self.instrument.split(":", 1)
        if self.book == "cash_mis":
            if exchange != "NSE":
                raise ValueError("cash MIS instruments must be NSE")
            if self.side == "BUY" and not (self.stop_loss < self.entry_price < self.target):
                raise ValueError("long cash requires stop < entry < target")
            if self.side == "SELL" and not (self.target < self.entry_price < self.stop_loss):
                raise ValueError("short cash requires target < entry < stop")
        elif self.book == "index_option":
            if exchange != "NFO":
                raise ValueError("index options must be NFO")
            nifty_ok = (
                symbol.startswith("NIFTY")
                and not symbol.startswith("NIFTYNXT")
                and (symbol.endswith("CE") or symbol.endswith("PE"))
            )
            bank_ok = symbol.startswith("BANKNIFTY") and (symbol.endswith("CE") or symbol.endswith("PE"))
            if not (nifty_ok or bank_ok):
                raise ValueError("options are Nifty CE/PE or Bank Nifty monthly CE/PE only")
            if self.side != "BUY":
                raise ValueError("v1 options are buy-only; writing is forbidden")
            if "FUT" in symbol:
                raise ValueError("futures are forbidden")
            if not (self.stop_loss < self.entry_price < self.target):
                raise ValueError("long option requires stop < entry < target")
        if self.expires_at <= self.created_at:
            raise ValueError("expires_at must be after created_at")
        if self.quantity is not None:
            raise ValueError("agents must not choose quantity")
        return self


class RiskDecision(BaseModel):
    proposal_id: str
    action: Literal["approve", "resize", "reject"]
    quantity: int = 0
    reasons: list[str] = Field(default_factory=list)
    risk_rupees: float = 0.0
    notional: float = 0.0
