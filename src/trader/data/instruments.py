"""Daily instrument dump keyed by exchange:tradingsymbol."""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from trader.clock import now_ist
from trader.db import get_conn, init_db

log = logging.getLogger(__name__)


class InstrumentStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        init_db(path)

    def replace_all(self, rows: Iterable[dict[str, Any]]) -> int:
        now = now_ist().isoformat()
        count = 0
        with get_conn(self.path) as conn:
            conn.execute("DELETE FROM instruments")
            for row in rows:
                conn.execute(
                    """
                    INSERT INTO instruments (
                        instrument_token, exchange, tradingsymbol, name, instrument_type,
                        segment, lot_size, tick_size, expiry, strike, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row.get("instrument_token"),
                        row.get("exchange"),
                        row.get("tradingsymbol"),
                        row.get("name"),
                        row.get("instrument_type"),
                        row.get("segment"),
                        row.get("lot_size") or 1,
                        row.get("tick_size") or 0.05,
                        str(row.get("expiry") or "") or None,
                        row.get("strike"),
                        now,
                    ),
                )
                count += 1
        log.info("Stored %s instruments", count)
        return count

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
        with get_conn(self.path) as conn:
            rows = conn.execute(
                """
                SELECT * FROM instruments
                WHERE exchange='NFO'
                  AND instrument_type IN ('CE', 'PE')
                  AND (name='NIFTY' OR tradingsymbol LIKE 'NIFTY2%')
                  AND tradingsymbol NOT LIKE 'NIFTYNXT%'
                """
            ).fetchall()
        items = [dict(r) for r in rows]
        if expiry:
            items = [r for r in items if str(r.get("expiry") or "")[:10] == str(expiry)[:10]]
        return items

    def lot_size_for(self, instrument: str) -> int | None:
        exchange, symbol = instrument.split(":", 1)
        row = self.get(exchange, symbol)
        if not row or row.get("lot_size") in (None, ""):
            return None
        return int(row["lot_size"])

    def last_refresh(self) -> datetime | None:
        with get_conn(self.path) as conn:
            row = conn.execute("SELECT MAX(updated_at) AS ts FROM instruments").fetchone()
        if not row or not row["ts"]:
            return None
        return datetime.fromisoformat(row["ts"])
