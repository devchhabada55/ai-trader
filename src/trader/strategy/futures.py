"""Near-month index futures used only as a VWAP/volume data source."""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Any

from trader.clock import now_ist
from trader.strategy.options import _as_date, nearest_expiry
from trader.strategy.setups import Bar, vwap

log = logging.getLogger(__name__)

STALE_MINUTES = 10


def futures_instrument(row: dict[str, Any]) -> str:
    return f"NFO:{row['tradingsymbol']}"


def near_month_future(rows: list[dict[str, Any]], today: date) -> dict[str, Any] | None:
    futures = [
        row
        for row in rows
        if str(row.get("instrument_type") or "") == "FUT"
        or str(row.get("tradingsymbol") or "").endswith("FUT")
    ]
    expiry = nearest_expiry(futures, today)
    if expiry is None:
        return None
    matches = [row for row in futures if _as_date(row.get("expiry")) == expiry]
    if not matches:
        return None
    matches.sort(key=lambda row: str(row.get("tradingsymbol") or ""))
    return matches[0]


def futures_vwap_bars(
    bars: list[Bar] | None,
    now: datetime,
    max_age_minutes: int = STALE_MINUTES,
) -> tuple[list[Bar] | None, str | None]:
    ts = now_ist(now)
    if not bars:
        return None, "missing"
    last = bars[-1]
    last_ts = now_ist(last.ts)
    if last_ts.date() != ts.date():
        return None, "stale"
    last_close = last_ts + timedelta(minutes=5)
    if ts - last_close > timedelta(minutes=max_age_minutes):
        return None, "stale"
    if vwap(bars) is None:
        return None, "no volume"
    return bars, None


def mark_vwap_unavailable(underlying: str, reason: str) -> None:
    log.warning("Futures VWAP unavailable for %s: %s", underlying, reason)
