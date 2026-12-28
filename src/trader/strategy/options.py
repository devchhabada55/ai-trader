"""Select defined-risk Nifty CE/PE and Bank Nifty monthly CE/PE contracts."""

from __future__ import annotations

import logging
import re
from datetime import date, datetime
from typing import Any

from trader.backtest.costs import apply_slippage, option_round_trip_cost
from trader.config import get_settings
from trader.data.instruments import InstrumentStore
from trader.paper.quotes import validate_entry_quote
from trader.schemas.cards import RegimeTag

log = logging.getLogger(__name__)

NIFTY = "NSE:NIFTY 50"
BANKNIFTY = "NSE:NIFTY BANK"
INDEX_SPOTS = (NIFTY, BANKNIFTY)

MONTH_CODES = {
    "JAN": 1,
    "FEB": 2,
    "MAR": 3,
    "APR": 4,
    "MAY": 5,
    "JUN": 6,
    "JUL": 7,
    "AUG": 8,
    "SEP": 9,
    "OCT": 10,
    "NOV": 11,
    "DEC": 12,
}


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


def option_underlying(instrument: str) -> str:
    symbol = instrument.split(":")[-1].upper()
    if symbol.startswith("BANKNIFTY"):
        return "BANKNIFTY"
    if symbol.startswith("NIFTY"):
        return "NIFTY"
    return symbol


def lot_fallback(row: dict[str, Any] | None = None, instrument: str | None = None) -> int:
    settings = get_settings()
    symbol = ""
    if row:
        symbol = str(row.get("tradingsymbol") or "")
        if row.get("lot_size") not in (None, ""):
            try:
                lot = int(row["lot_size"])
                return lot
            except (TypeError, ValueError):
                return 0
    if instrument:
        symbol = instrument.split(":")[-1]
    if symbol.startswith("BANKNIFTY"):
        return settings.risk.banknifty_lot_size
    return settings.risk.nifty_lot_size


def is_monthly_option_symbol(tradingsymbol: str, underlying: str, expiry: date) -> bool:
    """Identify NSE monthly option symbols (YYMMM) without assuming a weekday."""
    match = re.match(
        rf"^{re.escape(underlying.upper())}(\d{{2}})(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)\d+(CE|PE)$",
        tradingsymbol.upper(),
    )
    if not match:
        return False
    yy = int(match.group(1))
    mmm = MONTH_CODES[match.group(2)]
    return (expiry.year % 100) == yy and expiry.month == mmm


def is_weekly_option_symbol(tradingsymbol: str, underlying: str) -> bool:
    """Identify NSE weekly option symbols (YY + 1-char month + DD)."""
    return bool(
        re.match(
            rf"^{re.escape(underlying.upper())}\d{{2}}[1-9OND]\d{{2}}\d+(CE|PE)$",
            tradingsymbol.upper(),
        )
    )


def nearest_expiry(rows: list[dict[str, Any]], today: date) -> date | None:
    expiries = sorted(
        {
            d
            for d in (_as_date(row.get("expiry")) for row in rows)
            if d is not None and d >= today
        }
    )
    return expiries[0] if expiries else None


def expiry_rule_for(underlying: str) -> str:
    cfg = get_settings().paper
    if underlying.upper() == "BANKNIFTY":
        return str(cfg.banknifty_expiry_rule or "monthly").lower()
    return str(cfg.nifty_expiry_rule or "nearest").lower()


def select_expiry(
    rows: list[dict[str, Any]],
    today: date,
    *,
    underlying: str = "NIFTY",
    rule: str | None = None,
    futures_rows: list[dict[str, Any]] | None = None,
) -> tuple[date | None, str]:
    """Select contract expiry using the underlying's configured rule and actual instrument master dates."""
    active_rule = (rule or expiry_rule_for(underlying)).lower()
    valid_rows: list[tuple[dict[str, Any], date]] = []
    for row in rows:
        exp = _as_date(row.get("expiry"))
        if exp is None or exp < today:
            continue
        lot = lot_fallback(row)
        if lot <= 0:
            continue
        valid_rows.append((row, exp))

    if not valid_rows:
        reason = f"no valid non-expired {underlying} contracts on or after {today.isoformat()}"
        log.warning("option_expiry_rejected underlying=%s rule=%s reason=%s", underlying, active_rule, reason)
        return None, reason

    if active_rule == "nearest":
        chosen = min(exp for _, exp in valid_rows)
        reason = f"nearest valid exchange expiry {chosen.isoformat()}"
        log.info("option_expiry_selected underlying=%s rule=%s expiry=%s reason=%s", underlying, active_rule, chosen.isoformat(), reason)
        return chosen, reason

    if active_rule == "monthly":
        fut_expiries = {
            exp
            for frow in (futures_rows or [])
            if (exp := _as_date(frow.get("expiry"))) is not None and exp >= today
        }
        monthly_candidates: list[tuple[date, str]] = []
        for row, exp in valid_rows:
            sym = str(row.get("tradingsymbol") or "")
            if is_monthly_option_symbol(sym, underlying, exp):
                source = "monthly symbol + exchange expiry"
                if fut_expiries and exp in fut_expiries:
                    source = "monthly symbol + futures exchange expiry"
                monthly_candidates.append((exp, source))
            elif fut_expiries and exp in fut_expiries and not is_weekly_option_symbol(sym, underlying):
                monthly_candidates.append((exp, "futures exchange monthly expiry"))

        if not monthly_candidates:
            reason = f"{underlying} monthly expiry unavailable; weekly substitution rejected"
            log.warning("option_expiry_rejected underlying=%s rule=%s reason=%s", underlying, active_rule, reason)
            return None, reason

        # Pick earliest valid monthly expiry (handling exchange holiday dates directly from contract data).
        by_month: dict[tuple[int, int], list[tuple[date, str]]] = {}
        for exp, source in monthly_candidates:
            by_month.setdefault((exp.year, exp.month), []).append((exp, source))
        earliest_month = min(by_month)
        # If multiple monthly candidates exist for the same month, take the latest date in that month.
        chosen, source = max(by_month[earliest_month], key=lambda item: item[0])
        reason = f"monthly expiry {chosen.isoformat()} from {source}"
        log.info("option_expiry_selected underlying=%s rule=%s expiry=%s reason=%s", underlying, active_rule, chosen.isoformat(), reason)
        return chosen, reason

    reason = f"unknown expiry rule {active_rule!r} for {underlying}"
    log.warning("option_expiry_rejected underlying=%s rule=%s reason=%s", underlying, active_rule, reason)
    return None, reason


def atm_strike(strikes: list[float], spot: float) -> float | None:
    if not strikes or spot <= 0:
        return None
    return min(strikes, key=lambda strike: (abs(strike - spot), strike))


def premium_budget(size_factor: float = 1.0) -> float:
    settings = get_settings()
    return settings.trading.capital * settings.risk.option_max_premium_pct / 100.0 * max(float(size_factor), 0.0)


def candidate_rows(
    store: InstrumentStore,
    spot: float,
    today: date,
    regime: RegimeTag | None = None,
    underlying: str = "NIFTY",
    calls_only: bool = False,
) -> list[dict[str, Any]]:
    if underlying == "BANKNIFTY":
        rows = store.banknifty_options(calls_only=calls_only)
        futures_rows = store.banknifty_futures()
    else:
        rows = store.nifty_options()
        futures_rows = store.nifty_futures()
    expiry, _reason = select_expiry(
        rows,
        today,
        underlying=underlying,
        futures_rows=futures_rows,
    )
    if expiry is None:
        return []
    chain = [
        row
        for row in rows
        if _as_date(row.get("expiry")) == expiry and lot_fallback(row) > 0
    ]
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
    allowed_types = {"CE"} if calls_only else {"CE", "PE"}
    if regime is not None:
        allowed_types = set()
        if regime.allow_ce:
            allowed_types.add("CE")
        if regime.allow_pe and not calls_only:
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
    prices: dict[str, Any],
    spot: float,
    budget: float | None = None,
    option_types: tuple[str, ...] = ("CE", "PE"),
    *,
    size_factor: float = 1.0,
    cash: float | None = None,
    used_open_risk: float = 0.0,
    max_spread_pct: float | None = None,
    now: datetime | None = None,
    diagnostics: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    settings = get_settings()
    factor = max(float(size_factor), 0.0)
    max_budget = premium_budget(factor) if budget is None else float(budget) * factor
    risk_cap = settings.trading.capital * settings.risk.combined_open_risk_pct / 100.0 * factor
    stop_pct = settings.paper.option_stop_pct / 100.0
    lots = max(int(settings.risk.option_max_lots), 0)
    chosen: list[dict[str, Any]] = []

    for option_type in option_types:
        typed = [row for row in rows if str(row.get("instrument_type")) == option_type]
        affordable: list[tuple[dict[str, Any], float, dict[str, Any]]] = []
        for row in typed:
            symbol = option_instrument(row)
            expiry = str(row.get("expiry") or "")[:10] or None
            try:
                lot = int(row.get("lot_size") or 0)
            except (TypeError, ValueError):
                lot = 0
            qty = lot * lots
            check = validate_entry_quote(
                prices.get(symbol),
                now=now,
                max_spread_pct=max_spread_pct,
            )
            record: dict[str, Any] = {
                "instrument": symbol,
                "underlying": option_underlying(symbol),
                "expiry": expiry,
                "strike": row.get("strike"),
                "option_type": option_type,
                "bid": check.quote.bid,
                "ask": check.quote.ask,
                "spread_pct": check.spread_pct,
                "lot_size": lot,
                "quantity": qty,
                "selected": False,
                "reason": None,
            }
            if lot <= 0 or qty <= 0:
                record["reason"] = "invalid lot size"
                if diagnostics is not None:
                    diagnostics.append(record)
                continue
            if not check.ok or check.quote.ask is None:
                record["reason"] = check.reason or "invalid quote"
                log.warning(
                    "option_quote_rejected instrument=%s bid=%s ask=%s spread_pct=%s reason=%s",
                    symbol,
                    check.quote.bid,
                    check.quote.ask,
                    check.spread_pct,
                    record["reason"],
                )
                if diagnostics is not None:
                    diagnostics.append(record)
                continue

            ask_fill = apply_slippage(float(check.quote.ask), "BUY")
            premium = ask_fill * qty
            charges = option_round_trip_cost(premium, premium)["total"]
            total_cost = premium + charges
            stop_risk = min(premium, premium * stop_pct)
            record["ask_fill"] = round(ask_fill, 4)
            record["total_cost"] = round(total_cost, 2)

            if total_cost > max_budget + 1e-9:
                record["reason"] = (
                    f"1 lot ask cost {total_cost:.2f} exceeds budget {max_budget:.2f}"
                )
                if diagnostics is not None:
                    diagnostics.append(record)
                continue
            if cash is not None and total_cost > cash + 1e-9:
                record["reason"] = f"1 lot ask cost {total_cost:.2f} exceeds available cash {cash:.2f}"
                if diagnostics is not None:
                    diagnostics.append(record)
                continue
            if used_open_risk + stop_risk > risk_cap + 1e-6:
                record["reason"] = (
                    f"1 lot stop risk {stop_risk:.2f} exceeds combined open-risk cap {risk_cap:.2f}"
                )
                if diagnostics is not None:
                    diagnostics.append(record)
                continue
            affordable.append((row, total_cost, record))

        if not affordable:
            continue
        affordable.sort(key=lambda item: (abs(float(item[0]["strike"]) - spot), item[1]))
        winner_row, _winner_cost, winner_rec = affordable[0]
        winner_rec["selected"] = True
        winner_rec["reason"] = "selected"
        if diagnostics is not None:
            diagnostics.append(winner_rec)
            for _other_row, _other_cost, other_rec in affordable[1:]:
                other_rec["reason"] = "not nearest affordable strike"
                diagnostics.append(other_rec)
        chosen.append(winner_row)
    return chosen
