"""Parse and validate Kite or test quotes: last, bid, ask, spread, and freshness."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from trader.clock import now_ist
from trader.config import get_settings


@dataclass(frozen=True)
class Quote:
    last: float | None = None
    bid: float | None = None
    ask: float | None = None
    timestamp: datetime | None = None

    @property
    def valid_bid(self) -> bool:
        return self.bid is not None and self.bid > 0

    @property
    def valid_ask(self) -> bool:
        return self.ask is not None and self.ask > 0

    @property
    def has_bid_ask(self) -> bool:
        return self.valid_bid and self.valid_ask and self.ask >= self.bid


@dataclass(frozen=True)
class QuoteValidation:
    ok: bool
    quote: Quote
    spread_pct: float | None = None
    reason: str | None = None


def _raw_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _num(value: Any) -> float | None:
    px = _raw_float(value)
    return px if px is not None and px > 0 else None


def _depth_raw(levels: Any) -> float | None:
    if not levels:
        return None
    first = levels[0] if isinstance(levels, list) else None
    if not isinstance(first, dict):
        return None
    return _raw_float(first.get("price"))


def _parse_timestamp(value: Any) -> tuple[bool, datetime | None]:
    """Return (present, parsed_ist_datetime)."""
    if not isinstance(value, dict):
        return False, None
    key = None
    for candidate in ("timestamp", "quote_ts", "last_trade_time"):
        if candidate in value:
            key = candidate
            break
    if key is None:
        return False, None
    raw = value.get(key)
    if raw is None or raw == "":
        return True, None
    if isinstance(raw, datetime):
        return True, now_ist(raw)
    if isinstance(raw, str):
        try:
            return True, now_ist(datetime.fromisoformat(raw))
        except ValueError:
            return True, None
    return True, None


def spread_pct(bid: float, ask: float) -> float:
    """Midpoint spread percentage: ((ask - bid) / ((ask + bid) / 2)) * 100."""
    mid = (bid + ask) / 2.0
    if mid <= 0:
        return float("inf")
    return ((ask - bid) / mid) * 100.0


def parse_quote(value: Any) -> Quote:
    if value is None:
        return Quote()
    if isinstance(value, (int, float)):
        return Quote(last=_num(value))
    if not isinstance(value, dict):
        return Quote()
    last = _num(value.get("last") if value.get("last") is not None else value.get("last_price"))
    raw_bid = _raw_float(value.get("bid") if value.get("bid") is not None else value.get("buy_price"))
    raw_ask = _raw_float(value.get("ask") if value.get("ask") is not None else value.get("sell_price"))
    depth = value.get("depth") or {}
    if raw_bid is None:
        raw_bid = _depth_raw(depth.get("buy"))
    if raw_ask is None:
        raw_ask = _depth_raw(depth.get("sell"))
    bid = raw_bid if raw_bid is not None and raw_bid > 0 else None
    ask = raw_ask if raw_ask is not None and raw_ask > 0 else None
    _, ts = _parse_timestamp(value)
    return Quote(last=last, bid=bid, ask=ask, timestamp=ts)


def validate_entry_quote(
    value: Any,
    now: datetime | None = None,
    max_spread_pct: float | None = None,
    max_age_seconds: int | None = None,
) -> QuoteValidation:
    """Validate an entry quote strictly using bid/ask (never substituting last)."""
    cfg = get_settings().paper
    max_spread = float(cfg.option_max_spread_pct if max_spread_pct is None else max_spread_pct)
    max_age = int(cfg.quote_max_age_seconds if max_age_seconds is None else max_age_seconds)
    quote = parse_quote(value)

    if value is None:
        return QuoteValidation(False, quote, None, "missing quote")
    if isinstance(value, (int, float)):
        return QuoteValidation(
            False,
            quote,
            None,
            "missing bid or ask; last price cannot substitute for entry ask",
        )
    if not isinstance(value, dict):
        return QuoteValidation(False, quote, None, "invalid quote format")

    raw_bid = _raw_float(value.get("bid") if value.get("bid") is not None else value.get("buy_price"))
    raw_ask = _raw_float(value.get("ask") if value.get("ask") is not None else value.get("sell_price"))
    depth = value.get("depth") or {}
    if raw_bid is None:
        raw_bid = _depth_raw(depth.get("buy"))
    if raw_ask is None:
        raw_ask = _depth_raw(depth.get("sell"))

    if raw_bid is None or raw_ask is None:
        return QuoteValidation(False, quote, None, "missing bid or ask")
    if raw_bid <= 0 or raw_ask <= 0:
        return QuoteValidation(False, quote, None, "zero or negative bid or ask")
    if raw_ask < raw_bid:
        return QuoteValidation(False, quote, None, f"crossed quote: ask {raw_ask} below bid {raw_bid}")

    ts_present, ts = _parse_timestamp(value)
    if not ts_present:
        return QuoteValidation(False, quote, None, "missing quote timestamp")
    if ts is None:
        return QuoteValidation(False, quote, None, "invalid quote timestamp")
    ref_now = now_ist(now)
    age = (ref_now - ts).total_seconds()
    if age > max_age:
        return QuoteValidation(
            False,
            quote,
            round(spread_pct(raw_bid, raw_ask), 4),
            f"stale quote timestamp: age {age:.1f}s exceeds max {max_age}s",
        )
    if age < -max_age:
        return QuoteValidation(
            False,
            quote,
            round(spread_pct(raw_bid, raw_ask), 4),
            f"invalid future quote timestamp: offset {-age:.1f}s",
        )

    measured = spread_pct(raw_bid, raw_ask)
    if measured > max_spread + 1e-9:
        return QuoteValidation(
            False,
            quote,
            round(measured, 4),
            f"spread {measured:.2f}% exceeds max {max_spread:.2f}%",
        )
    return QuoteValidation(True, quote, round(measured, 4), None)


def quote_last(value: Any) -> float | None:
    return parse_quote(value).last
