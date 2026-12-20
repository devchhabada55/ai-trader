"""Select defined-risk Nifty CE/PE contracts for the paper loop."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from trader.config import get_settings
from trader.data.instruments import InstrumentStore
from trader.schemas.cards import RegimeTag

NIFTY = "NSE:NIFTY 50"


def _as_date(value: Any) -> date | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def option_instrument(row: dict[str, Any]) -> str:
    return f"NFO:{row['tradingsymbol']}"


def nearest_expiry(rows: list[dict[str, Any]], today: date) -> date | None:
    expiries = sorted({d for d in (_as_date(row.get("expiry")) for row in rows) if d is not None})
    future = [item for item in expiries if item >= today]
    if future:
        return future[0]
    return expiries[-1] if expiries else None


def atm_strike(strikes: list[float], spot: float) -> float | None:
    if not strikes or spot <= 0:
        return None
    return min(strikes, key=lambda strike: (abs(strike - spot), strike))


def premium_budget(size_factor: float = 1.0) -> float:
    settings = get_settings()
    # Options are already 1 lot and defined-risk, so the cash size haircut is not applied.
    _ = size_factor
    return settings.trading.capital * settings.risk.option_max_premium_pct / 100.0


def candidate_rows(
    store: InstrumentStore,
    spot: float,
    today: date,
    regime: RegimeTag | None = None,
) -> list[dict[str, Any]]:
    rows = store.nifty_options()
    expiry = nearest_expiry(rows, today)
    if expiry is None:
        return []
    chain = [row for row in rows if _as_date(row.get("expiry")) == expiry]
    strikes = sorted({float(row["strike"]) for row in chain if row.get("strike") is not None})
    atm = atm_strike(strikes, spot)
    if atm is None:
        return []
    nearby = {atm}
    below = [strike for strike in strikes if strike < atm]
    above = [strike for strike in strikes if strike > atm]
    if below:
        nearby.add(below[-1])
    if above:
        nearby.add(above[0])
    allowed_types = {"CE", "PE"}
    if regime is not None:
        allowed_types = set()
        if regime.allow_ce:
            allowed_types.add("CE")
        if regime.allow_pe:
            allowed_types.add("PE")
    selected = []
    for row in chain:
        if float(row.get("strike") or 0) not in nearby:
            continue
        if str(row.get("instrument_type") or "") not in allowed_types:
            continue
        selected.append(row)
    return selected


def pick_affordable(
    rows: list[dict[str, Any]],
    prices: dict[str, float],
    spot: float,
    budget: float | None = None,
) -> list[dict[str, Any]]:
    budget = premium_budget() if budget is None else budget
    chosen: list[dict[str, Any]] = []
    for option_type in ("CE", "PE"):
        typed = [row for row in rows if str(row.get("instrument_type")) == option_type]
        affordable = []
        for row in typed:
            symbol = option_instrument(row)
            last = prices.get(symbol)
            lot = int(row.get("lot_size") or get_settings().risk.nifty_lot_size)
            if last is None or last <= 0:
                continue
            if last * lot <= budget:
                affordable.append(row)
        if not affordable:
            continue
        affordable.sort(
            key=lambda row: (
                abs(float(row["strike"]) - spot),
                float(prices[option_instrument(row)]) * int(row.get("lot_size") or 65),
            )
        )
        chosen.append(affordable[0])
    return chosen
