"""Persist paper trades so multi-day P&L survives restarts."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from trader.clock import now_ist
from trader.db import get_conn, init_db


class PaperJournal:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        init_db(path)

    def open_trade(self, row: dict[str, Any]) -> None:
        with get_conn(self.path) as conn:
            conn.execute(
                """
                INSERT INTO paper_trades (
                    trade_id, trade_date, instrument, side, setup, quantity, entry,
                    stop_loss, target, status, research_json, opened_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)
                """,
                (
                    row["trade_id"],
                    row["trade_date"],
                    row["instrument"],
                    row["side"],
                    row["setup"],
                    row["quantity"],
                    row["entry"],
                    row["stop_loss"],
                    row["target"],
                    json.dumps(row.get("research") or {}, default=str),
                    row.get("opened_at") or now_ist().isoformat(),
                ),
            )

    def close_trade(
        self, trade_id: str, exit_price: float, pnl: float, reason: str
    ) -> None:
        with get_conn(self.path) as conn:
            conn.execute(
                """
                UPDATE paper_trades
                SET exit_price=?, pnl=?, status='closed', exit_reason=?, closed_at=?
                WHERE trade_id=?
                """,
                (exit_price, pnl, reason, now_ist().isoformat(), trade_id),
            )

    def trades_on(self, trade_date: str) -> list[dict]:
        with get_conn(self.path) as conn:
            rows = conn.execute(
                "SELECT * FROM paper_trades WHERE trade_date=? ORDER BY opened_at",
                (trade_date,),
            ).fetchall()
        return [dict(r) for r in rows]

    def open_trades(self) -> list[dict]:
        with get_conn(self.path) as conn:
            rows = conn.execute(
                "SELECT * FROM paper_trades WHERE status='open' ORDER BY opened_at"
            ).fetchall()
        return [dict(r) for r in rows]

    def recent(self, limit: int = 50) -> list[dict]:
        with get_conn(self.path) as conn:
            rows = conn.execute(
                "SELECT * FROM paper_trades ORDER BY opened_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def count_entries(self, trade_date: str) -> int:
        with get_conn(self.path) as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM paper_trades WHERE trade_date=?",
                (trade_date,),
            ).fetchone()
        return int(row["n"] if row else 0)

    def realized_pnl(self, trade_date: str | None = None) -> float:
        with get_conn(self.path) as conn:
            if trade_date:
                row = conn.execute(
                    "SELECT COALESCE(SUM(pnl), 0) AS pnl FROM paper_trades WHERE trade_date=? AND status='closed'",
                    (trade_date,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT COALESCE(SUM(pnl), 0) AS pnl FROM paper_trades WHERE status='closed'"
                ).fetchone()
        return float(row["pnl"] if row else 0)
