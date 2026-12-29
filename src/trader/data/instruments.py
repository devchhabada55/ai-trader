"""Daily instrument dump keyed by exchange:tradingsymbol with validation and session caching."""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable

from trader.clock import now_ist
from trader.config import DEFAULT_SYMBOLS
from trader.db import audit, get_conn, init_db, kv_get, kv_set

log = logging.getLogger(__name__)


def _parse_expiry(value: Any) -> date | None:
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


def _parse_positive_int(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def validate_instrument_rows(
    rows: Iterable[dict[str, Any]],
    today: date | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Validate symbol, exchange, instrument token, lot size, and expiry."""
    valid: list[dict[str, Any]] = []
    errors: list[str] = []
    for idx, row in enumerate(rows):
        if not isinstance(row, dict):
            errors.append(f"row {idx}: not a mapping")
            continue
        exchange = str(row.get("exchange") or "").strip()
        symbol = str(row.get("tradingsymbol") or "").strip()
        token = _parse_positive_int(row.get("instrument_token"))
        if not exchange or not symbol:
            errors.append(f"row {idx}: missing exchange or tradingsymbol")
            continue
        if token is None:
            errors.append(f"{exchange}:{symbol}: invalid instrument_token")
            continue

        inst_type = str(row.get("instrument_type") or "").strip()
        segment = str(row.get("segment") or "").strip().upper()
        is_derivative = exchange == "NFO" or inst_type in {"CE", "PE", "FUT"}
        # Kite index rows are not tradable, so lot_size and tick_size arrive as 0.
        is_index = segment in {"INDICES", "NSE-INDICES"}
        raw_lot = row.get("lot_size")
        if is_index and raw_lot in (None, "", 0, "0", 0.0):
            lot_size = 1
        elif raw_lot in (None, "") and not is_derivative:
            lot_size = 1
        else:
            lot_size = _parse_positive_int(raw_lot)
        if lot_size is None:
            errors.append(f"{exchange}:{symbol}: invalid lot_size {raw_lot!r}")
            continue

        raw_expiry = row.get("expiry")
        expiry_str: str | None = None
        if raw_expiry not in (None, ""):
            parsed_expiry = _parse_expiry(raw_expiry)
            if parsed_expiry is None:
                errors.append(f"{exchange}:{symbol}: invalid expiry {raw_expiry!r}")
                continue
            if today is not None and is_derivative and parsed_expiry < today:
                errors.append(f"{exchange}:{symbol}: expired contract {parsed_expiry.isoformat()}")
                continue
            expiry_str = parsed_expiry.isoformat()
        elif is_derivative:
            errors.append(f"{exchange}:{symbol}: missing expiry")
            continue

        clean = dict(row)
        clean["exchange"] = exchange
        clean["tradingsymbol"] = symbol
        clean["instrument_token"] = token
        clean["lot_size"] = lot_size
        clean["tick_size"] = float(row.get("tick_size") or 0.05)
        clean["expiry"] = expiry_str
        valid.append(clean)
    return valid, errors


class InstrumentStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        self._last_failed_attempt_at: datetime | None = None
        init_db(path)

    def count(self) -> int:
        with get_conn(self.path) as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM instruments").fetchone()
        return int(row["n"] if row else 0)

    def replace_all(
        self,
        rows: Iterable[dict[str, Any]],
        *,
        now: datetime | None = None,
        validate_expiry_against: date | None = None,
    ) -> int:
        ts = now_ist(now)
        valid, errors = validate_instrument_rows(rows, today=validate_expiry_against)
        if not valid:
            reason = "; ".join(errors[:5]) or "empty instrument master"
            raise ValueError(f"instrument validation failed: {reason}")
        if errors:
            log.warning("Filtered %s invalid/expired instrument rows during load", len(errors))
        stamp = ts.isoformat()
        payload = [
            (
                row["instrument_token"],
                row["exchange"],
                row["tradingsymbol"],
                row.get("name"),
                row.get("instrument_type"),
                row.get("segment"),
                row["lot_size"],
                row["tick_size"],
                row["expiry"],
                row.get("strike"),
                stamp,
            )
            for row in valid
        ]
        with get_conn(self.path) as conn:
            conn.execute("DELETE FROM instruments")
            conn.executemany(
                """
                INSERT INTO instruments (
                    instrument_token, exchange, tradingsymbol, name, instrument_type,
                    segment, lot_size, tick_size, expiry, strike, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(exchange, tradingsymbol) DO UPDATE SET
                    instrument_token=excluded.instrument_token,
                    name=excluded.name,
                    instrument_type=excluded.instrument_type,
                    segment=excluded.segment,
                    lot_size=excluded.lot_size,
                    tick_size=excluded.tick_size,
                    expiry=excluded.expiry,
                    strike=excluded.strike,
                    updated_at=excluded.updated_at
                """,
                payload,
            )
        session_day = (validate_expiry_against or ts.date()).isoformat()
        kv_set(
            "instruments_refresh",
            {
                "ok": True,
                "count": len(valid),
                "rejected": len(errors),
                "date": session_day,
                "at": stamp,
            },
            self.path,
        )
        log.info(
            "instruments_refreshed count=%s rejected=%s date=%s at=%s",
            len(valid),
            len(errors),
            session_day,
            stamp,
        )
        return len(valid)

    def refresh_date(self) -> str | None:
        meta = kv_get("instruments_refresh", None, self.path)
        if isinstance(meta, dict) and meta.get("ok") and meta.get("date"):
            return str(meta["date"])
        last = self.last_refresh()
        return last.date().isoformat() if last else None

    def is_stale(self, today: date | None = None) -> bool:
        target = today or now_ist().date()
        if self.count() <= 0:
            return True
        if any(self.token_for(symbol) is None for symbol in DEFAULT_SYMBOLS):
            return True
        ref_date = self.refresh_date()
        if not ref_date:
            return True
        return ref_date < target.isoformat()

    def refresh_if_needed(
        self,
        fetch_fn: Callable[[], Iterable[dict[str, Any]]],
        *,
        today: date | None = None,
        now: datetime | None = None,
        force: bool = False,
        retry_after_minutes: int = 15,
    ) -> dict[str, Any]:
        ts = now_ist(now)
        session_day = today or ts.date()
        if not force and not self.is_stale(session_day):
            return {
                "ok": True,
                "refreshed": False,
                "count": self.count(),
                "date": self.refresh_date(),
                "at": self.last_refresh().isoformat() if self.last_refresh() else None,
            }
        previous_count = self.count()
        if (
            not force
            and previous_count > 0
            and self._last_failed_attempt_at is not None
            and (ts - self._last_failed_attempt_at) < timedelta(minutes=retry_after_minutes)
        ):
            return {
                "ok": False,
                "refreshed": False,
                "preserved_previous": True,
                "count": previous_count,
                "date": self.refresh_date(),
                "error": "refresh_retry_backoff",
            }
        previous_meta = kv_get("instruments_refresh", None, self.path)
        try:
            rows = list(fetch_fn())
            count = self.replace_all(rows, now=ts, validate_expiry_against=session_day)
            self._last_failed_attempt_at = None
            return {
                "ok": True,
                "refreshed": True,
                "count": count,
                "date": session_day.isoformat(),
                "at": ts.isoformat(),
            }
        except Exception as exc:
            self._last_failed_attempt_at = ts
            log.warning(
                "instruments_refresh_failed date=%s preserved_count=%s error=%s",
                session_day.isoformat(),
                previous_count,
                exc,
            )
            audit(
                "instrument_refresh_failed",
                {
                    "date": session_day.isoformat(),
                    "preserved_count": previous_count,
                    "error": str(exc),
                },
                self.path,
            )
            if isinstance(previous_meta, dict):
                kv_set("instruments_refresh", previous_meta, self.path)
            return {
                "ok": False,
                "refreshed": False,
                "preserved_previous": previous_count > 0,
                "count": previous_count,
                "date": self.refresh_date(),
                "error": str(exc),
            }

    def rows_for_token(self, instrument_token: int) -> list[dict[str, Any]]:
        with get_conn(self.path) as conn:
            rows = conn.execute(
                "SELECT * FROM instruments WHERE instrument_token=?",
                (int(instrument_token),),
            ).fetchall()
        return [dict(row) for row in rows]

    def validate_contract(
        self, instrument: str, today: date | None = None
    ) -> tuple[bool, str | None, dict[str, Any] | None]:
        """Require a unique validated instrument-master row before an NFO paper order."""
        if ":" not in instrument:
            return False, f"invalid instrument symbol {instrument}", None
        exchange, symbol = instrument.split(":", 1)
        if not exchange or not symbol:
            return False, f"invalid instrument symbol {instrument}", None
        row = self.get(exchange, symbol)
        if row is None:
            return False, f"missing instrument-master row for {instrument}", None
        if str(row.get("exchange") or "") != exchange or str(row.get("tradingsymbol") or "") != symbol:
            return False, f"instrument-master mismatch for {instrument}", row
        token = _parse_positive_int(row.get("instrument_token"))
        if token is None:
            return False, f"invalid instrument token for {instrument}", row
        matches = self.rows_for_token(token)
        if len(matches) != 1:
            return False, f"ambiguous instrument-master token {token} for {instrument}", row
        lot = _parse_positive_int(row.get("lot_size"))
        if lot is None:
            return False, f"invalid lot size for {instrument}", row
        if exchange == "NFO":
            exp = _parse_expiry(row.get("expiry"))
            if exp is None:
                return False, f"invalid or missing expiry for {instrument}", row
            check_day = today or now_ist().date()
            if exp < check_day:
                return False, f"expired contract {instrument} ({exp.isoformat()})", row
        return True, None, row

    def get(self, exchange: str, tradingsymbol: str) -> dict | None:
        with get_conn(self.path) as conn:
            row = conn.execute(
                "SELECT * FROM instruments WHERE exchange=? AND tradingsymbol=?",
                (exchange, tradingsymbol),
            ).fetchone()
        return dict(row) if row else None

    def token_for(self, instrument: str) -> int | None:
        exchange, symbol = instrument.split(":", 1)
        row = self.get(exchange, symbol)
        return int(row["instrument_token"]) if row else None

    def list_equity(self) -> list[dict]:
        with get_conn(self.path) as conn:
            rows = conn.execute(
                "SELECT * FROM instruments WHERE exchange='NSE' AND instrument_type='EQ'"
            ).fetchall()
        return [dict(r) for r in rows]

    def nifty_options(self, expiry: str | None = None) -> list[dict]:
        return self._index_options(
            """
            SELECT * FROM instruments
            WHERE exchange='NFO'
              AND instrument_type IN ('CE', 'PE')
              AND (name='NIFTY' OR tradingsymbol LIKE 'NIFTY2%')
              AND tradingsymbol NOT LIKE 'NIFTYNXT%'
              AND tradingsymbol NOT LIKE 'BANKNIFTY%'
            """,
            expiry,
        )

    def banknifty_options(self, expiry: str | None = None, calls_only: bool = False) -> list[dict]:
        types = "('CE')" if calls_only else "('CE', 'PE')"
        return self._index_options(
            f"""
            SELECT * FROM instruments
            WHERE exchange='NFO'
              AND instrument_type IN {types}
              AND (name='BANKNIFTY' OR tradingsymbol LIKE 'BANKNIFTY%')
            """,
            expiry,
        )

    def nifty_futures(self) -> list[dict]:
        with get_conn(self.path) as conn:
            rows = conn.execute(
                """
                SELECT * FROM instruments
                WHERE exchange='NFO'
                  AND instrument_type='FUT'
                  AND (name='NIFTY' OR tradingsymbol LIKE 'NIFTY%')
                  AND tradingsymbol NOT LIKE 'NIFTYNXT%'
                  AND tradingsymbol NOT LIKE 'BANKNIFTY%'
                """
            ).fetchall()
        return [dict(r) for r in rows]

    def banknifty_futures(self) -> list[dict]:
        with get_conn(self.path) as conn:
            rows = conn.execute(
                """
                SELECT * FROM instruments
                WHERE exchange='NFO'
                  AND instrument_type='FUT'
                  AND (name='BANKNIFTY' OR tradingsymbol LIKE 'BANKNIFTY%')
                """
            ).fetchall()
        return [dict(r) for r in rows]

    def _index_options(self, sql: str, expiry: str | None = None) -> list[dict]:
        with get_conn(self.path) as conn:
            rows = conn.execute(sql).fetchall()
        items = [dict(r) for r in rows]
        if expiry:
            items = [r for r in items if str(r.get("expiry") or "")[:10] == str(expiry)[:10]]
        return items

    def lot_size_for(self, instrument: str) -> int | None:
        exchange, symbol = instrument.split(":", 1)
        row = self.get(exchange, symbol)
        if not row or row.get("lot_size") in (None, ""):
            return None
        lot = _parse_positive_int(row["lot_size"])
        return lot

    def last_refresh(self) -> datetime | None:
        with get_conn(self.path) as conn:
            row = conn.execute("SELECT MAX(updated_at) AS ts FROM instruments").fetchone()
        if not row or not row["ts"]:
            return None
        return datetime.fromisoformat(row["ts"])
