"""Rebuild the paper account book from persisted journal trades."""

from __future__ import annotations

from typing import Any

from pathlib import Path

from trader.backtest.costs import apply_slippage, equity_round_trip_cost, option_round_trip_cost
from trader.clock import now_ist
from trader.db import audit, get_conn, init_db, kv_get, kv_set
from trader.paper.quotes import parse_quote

PNL_TOLERANCE = 1.0


def is_option_instrument(instrument: str, book: str | None = None) -> bool:
    return book == "index_option" or str(instrument).startswith("NFO:")


def round_trip_charges(instrument: str, buy_value: float, sell_value: float, book: str | None = None) -> float:
    costs = (
        option_round_trip_cost(buy_value, sell_value)
        if is_option_instrument(instrument, book)
        else equity_round_trip_cost(buy_value, sell_value)
    )
    return float(costs["total"])


def closed_trade_pnl(row: dict[str, Any]) -> tuple[float, float]:
    qty = abs(int(row["quantity"]))
    entry = float(row["entry"])
    exit_price = float(row["exit_price"])
    side = str(row.get("side") or "BUY")
    if side == "BUY":
        gross = (exit_price - entry) * qty
        charges = round_trip_charges(str(row["instrument"]), entry * qty, exit_price * qty)
    else:
        gross = (entry - exit_price) * qty
        charges = round_trip_charges(str(row["instrument"]), exit_price * qty, entry * qty)
    return gross - charges, charges


def mark_price(quote_value: Any, long: bool) -> tuple[float | None, str | None]:
    quote = parse_quote(quote_value)
    if long:
        if quote.valid_bid:
            return float(quote.bid), None
        if quote.last is not None:
            return float(quote.last), "no_bid_ask"
        return None, "missing bid and last price"
    if quote.valid_ask:
        return float(quote.ask), None
    if quote.last is not None:
        return float(quote.last), "no_bid_ask"
    return None, "missing ask and last price"


def liquidation_value(instrument: str, quantity: int, entry: float, mark: float, book: str | None = None) -> dict[str, float]:
    qty = abs(quantity)
    long = quantity > 0
    exit_side = "SELL" if long else "BUY"
    exit_fill = apply_slippage(mark, exit_side)
    if long:
        gross = (exit_fill - entry) * qty
        charges = round_trip_charges(instrument, entry * qty, exit_fill * qty, book)
        proceeds = exit_fill * qty - charges
    else:
        gross = (entry - exit_fill) * qty
        charges = round_trip_charges(instrument, exit_fill * qty, entry * qty, book)
        proceeds = -(exit_fill * qty) - charges
    return {
        "mark": mark,
        "exit_fill": exit_fill,
        "unrealized_gross": gross,
        "charges": charges,
        "unrealized_net": gross - charges,
        "liquidation_value": proceeds,
    }


ACCOUNT_KEY = "paper_account"
JOURNAL_META_KEY = "paper_journal_meta"


def reconstruct_account(
    capital: float,
    trades: list[dict[str, Any]],
    *,
    initialized: bool = False,
    expected_trade_count: int | None = None,
) -> dict[str, Any]:
    cash = float(capital)
    realized = 0.0
    charges = 0.0
    open_positions: list[dict[str, Any]] = []
    discrepancies: list[str] = []
    seen_open: set[str] = set()
    seen_ids: set[str] = set()

    ordered = sorted(trades, key=lambda row: str(row.get("opened_at") or ""))
    for row in ordered:
        trade_id = str(row.get("trade_id") or "")
        instrument = str(row.get("instrument") or "")
        status = str(row.get("status") or "")
        if not trade_id or trade_id in seen_ids:
            discrepancies.append(f"duplicate or missing trade_id {trade_id or '?'}")
            continue
        seen_ids.add(trade_id)
        try:
            qty = abs(int(row["quantity"]))
            entry = float(row["entry"])
        except (KeyError, TypeError, ValueError):
            discrepancies.append(f"{trade_id} is missing quantity or entry")
            continue
        if qty <= 0 or entry <= 0 or not instrument:
            discrepancies.append(f"{trade_id} has incomplete entry records")
            continue
        side = str(row.get("side") or "BUY")
        signed = qty if side == "BUY" else -qty
        cash -= signed * entry
        if status == "open":
            if instrument in seen_open:
                discrepancies.append(f"duplicate open instrument {instrument}")
            seen_open.add(instrument)
            open_positions.append(
                {
                    "trade_id": trade_id,
                    "instrument": instrument,
                    "side": side,
                    "quantity": signed,
                    "entry": entry,
                    "stop_loss": float(row.get("stop_loss") or 0),
                    "target": float(row.get("target") or 0),
                    "book": "index_option" if instrument.startswith("NFO:") else "cash_mis",
                }
            )
            continue
        if status != "closed":
            discrepancies.append(f"{trade_id} has unknown status {status}")
            cash += signed * entry
            continue
        if row.get("exit_price") is None or row.get("pnl") is None:
            discrepancies.append(f"{trade_id} is closed without exit price or P&L")
            cash += signed * entry
            continue
        exit_price = float(row["exit_price"])
        expected_pnl, trade_charges = closed_trade_pnl(row)
        stored_pnl = float(row["pnl"])
        if abs(expected_pnl - stored_pnl) > PNL_TOLERANCE:
            discrepancies.append(
                f"{trade_id} journal P&L {stored_pnl:.2f} disagrees with reconstructed {expected_pnl:.2f}"
            )
        cash += signed * exit_price
        cash -= trade_charges
        realized += stored_pnl
        charges += trade_charges

    open_premium = sum(abs(pos["quantity"]) * float(pos["entry"]) for pos in open_positions)
    expected_cash = float(capital) + realized - open_premium
    if abs(cash - expected_cash) > PNL_TOLERANCE:
        discrepancies.append(
            f"cash {cash:.2f} disagrees with capital + realized P&L - open premium {expected_cash:.2f}"
        )
    established = True
    if not trades:
        if expected_trade_count:
            discrepancies.append("journal is empty but recorded trade history is missing")
            established = False
        elif not initialized:
            discrepancies.append("paper account is not initialized")
            established = False
    elif expected_trade_count is not None and expected_trade_count != len(seen_ids):
        discrepancies.append(
            f"journal trade count {len(seen_ids)} disagrees with recorded history {expected_trade_count}"
        )
    return {
        "capital": float(capital),
        "cash": cash if established else None,
        "realized_pnl": realized if established else None,
        "charges": charges,
        "open_positions": open_positions if established else [],
        "open_premium": open_premium if established else None,
        "discrepancies": discrepancies,
        "ok": not discrepancies,
        "established": established,
        "initialized": initialized or bool(trades),
    }


def mark_account(book: dict[str, Any], positions: list[Any], prices: dict[str, Any]) -> dict[str, Any]:
    unrealized = 0.0
    liquidation = 0.0
    missing: list[str] = []
    marks: list[dict[str, Any]] = []
    for pos in positions:
        long = pos.quantity > 0
        px, flag = mark_price(prices.get(pos.instrument), long)
        if px is None:
            missing.append(pos.instrument)
            continue
        marked = liquidation_value(pos.instrument, pos.quantity, pos.average_price, px, pos.book)
        unrealized += marked["unrealized_net"]
        liquidation += marked["liquidation_value"] if long else marked["liquidation_value"]
        marks.append({"instrument": pos.instrument, "flag": flag, **marked})
    complete = not missing
    cash = float(book["cash"])
    realized_total = float(book["realized_pnl"])
    equity = cash + liquidation if complete else None
    return {
        "unrealized_pnl": unrealized if complete else None,
        "liquidation_value": liquidation if complete else None,
        "equity": equity,
        "marks": marks,
        "missing": missing,
        "complete": complete,
        "realized_pnl": realized_total,
        "cash": cash,
    }


def account_marker(path: Path | None = None) -> dict[str, Any] | None:
    marker = kv_get(ACCOUNT_KEY, None, path)
    return marker if isinstance(marker, dict) else None


def journal_meta(path: Path | None = None) -> dict[str, Any] | None:
    meta = kv_get(JOURNAL_META_KEY, None, path)
    return meta if isinstance(meta, dict) else None


def record_journal_meta(trades: list[dict[str, Any]], path: Path | None = None) -> dict[str, Any]:
    payload = {
        "trade_count": len(trades),
        "trade_ids": [str(row.get("trade_id") or "") for row in trades],
        "updated_at": now_ist().isoformat(),
    }
    kv_set(JOURNAL_META_KEY, payload, path)
    return payload


def _journal_trades(path: Path | None = None) -> list[dict[str, Any]]:
    init_db(path)
    with get_conn(path) as conn:
        rows = conn.execute("SELECT * FROM paper_trades ORDER BY opened_at").fetchall()
    return [dict(row) for row in rows]


def initialize_paper_account(capital: float, path: Path | None = None) -> dict[str, Any]:
    """Explicit first-run initialization. Never resets an existing account."""
    init_db(path)
    marker = account_marker(path)
    trades = _journal_trades(path)
    meta = journal_meta(path)
    recorded = int((meta or {}).get("trade_count") or 0)
    if marker and marker.get("initialized"):
        if not trades and recorded > 0:
            raise RuntimeError("refusing to reinitialize: journal history is missing")
        return marker
    if not trades and recorded > 0:
        raise RuntimeError("refusing to initialize: journal history is missing")
    payload = {
        "initialized": True,
        "capital": float(capital),
        "initialized_at": now_ist().isoformat(),
        "source": "existing_journal" if trades else "explicit_first_run",
    }
    kv_set(ACCOUNT_KEY, payload, path)
    if trades:
        record_journal_meta(trades, path)
    elif meta is None:
        record_journal_meta([], path)
    audit("paper_account_initialized", {"capital": float(capital), "trades": len(trades)}, path)
    return payload


def recover_paper_account(capital: float, trades: list[dict[str, Any]], path: Path | None = None) -> dict[str, Any]:
    marker = account_marker(path)
    meta = journal_meta(path)
    initialized = bool(marker and marker.get("initialized"))
    expected = None if meta is None or meta.get("trade_count") is None else int(meta["trade_count"])
    if trades and not initialized:
        initialize_paper_account(capital, path)
        initialized = True
        meta = journal_meta(path)
        expected = None if meta is None or meta.get("trade_count") is None else int(meta["trade_count"])
    return reconstruct_account(
        capital,
        trades,
        initialized=initialized,
        expected_trade_count=expected,
    )
