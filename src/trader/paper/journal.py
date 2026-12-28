"""Persist paper trades so multi-day P&L survives restarts."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from trader.clock import now_ist
from trader.config import database_backend
from trader.db import get_conn, init_db, kv_get, kv_set
from trader.paper.account import record_journal_meta
from trader.paper.ledger import PaperLedger, history_from_trades


class PaperJournal:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        init_db(path)
        self.ledger = PaperLedger(path)
        self._restore_from_ledger()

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
        self._sync_ledger()
        self._record_meta()

    def close_trade(
        self,
        trade_id: str,
        exit_price: float,
        pnl: float,
        reason: str,
        flags: str | None = None,
        closed_at: datetime | None = None,
    ) -> None:
        closed_iso = now_ist(closed_at).isoformat() if closed_at is not None else now_ist().isoformat()
        with get_conn(self.path) as conn:
            conn.execute(
                """
                UPDATE paper_trades
                SET exit_price=?, pnl=?, status='closed', exit_reason=?, closed_at=?, flags=?
                WHERE trade_id=?
                """,
                (exit_price, pnl, reason, closed_iso, flags, trade_id),
            )
        self._sync_ledger()
        self._record_meta()

    def all_trades(self) -> list[dict]:
        with get_conn(self.path) as conn:
            rows = conn.execute(
                "SELECT * FROM paper_trades ORDER BY opened_at"
            ).fetchall()
        return [dict(r) for r in rows]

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

    def open_trade_for(self, instrument: str) -> dict | None:
        with get_conn(self.path) as conn:
            row = conn.execute(
                """
                SELECT * FROM paper_trades
                WHERE status='open' AND instrument=?
                ORDER BY opened_at DESC
                LIMIT 1
                """,
                (instrument,),
            ).fetchone()
        return dict(row) if row else None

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

    def traded_instruments_on(self, trade_date: str) -> set[str]:
        with get_conn(self.path) as conn:
            rows = conn.execute(
                "SELECT DISTINCT instrument FROM paper_trades WHERE trade_date=?",
                (trade_date,),
            ).fetchall()
        return {str(row["instrument"]) for row in rows if row["instrument"]}

    def last_stop_loss_at(
        self,
        trade_date: str,
        underlying: str,
        direction: str,
    ) -> datetime | None:
        with get_conn(self.path) as conn:
            rows = conn.execute(
                """
                SELECT instrument, closed_at FROM paper_trades
                WHERE trade_date=? AND status='closed' AND exit_reason IN ('stop', 'stop_loss') AND closed_at IS NOT NULL
                ORDER BY closed_at DESC
                """,
                (trade_date,),
            ).fetchall()
        target_u = underlying.upper()
        target_d = direction.upper()
        for row in rows:
            sym = str(row["instrument"] or "").split(":")[-1].upper()
            row_u = "BANKNIFTY" if sym.startswith("BANKNIFTY") else ("NIFTY" if sym.startswith("NIFTY") else sym)
            row_d = "CE" if sym.endswith("CE") else ("PE" if sym.endswith("PE") else "")
            if row_u == target_u and row_d == target_d:
                try:
                    return now_ist(datetime.fromisoformat(str(row["closed_at"])))
                except ValueError:
                    continue
        return None

    def record_signal(self, entry: dict[str, Any]) -> None:
        recorded = entry.get("recorded_at")
        if isinstance(recorded, datetime):
            recorded = now_ist(recorded).isoformat()
        elif not recorded:
            recorded = now_ist().isoformat()
        with get_conn(self.path) as conn:
            conn.execute(
                """
                INSERT INTO paper_signals (
                    trade_date, recorded_at, instrument, expiry, underlying, strategy,
                    direction, signal_bar_ts, bid, ask, spread_pct, regime, status, reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(entry.get("trade_date") or ""),
                    str(recorded),
                    str(entry.get("instrument") or ""),
                    entry.get("expiry"),
                    entry.get("underlying"),
                    entry.get("strategy"),
                    entry.get("direction"),
                    entry.get("signal_bar_ts"),
                    entry.get("bid"),
                    entry.get("ask"),
                    entry.get("spread_pct"),
                    entry.get("regime"),
                    str(entry.get("status") or "rejected"),
                    entry.get("reason"),
                ),
            )

    def signals_on(self, trade_date: str, limit: int = 50) -> list[dict[str, Any]]:
        with get_conn(self.path) as conn:
            rows = conn.execute(
                """
                SELECT * FROM paper_signals
                WHERE trade_date=?
                ORDER BY id DESC
                LIMIT ?
                """,
                (trade_date, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def has_signal_attempt(
        self,
        trade_date: str,
        underlying: str,
        strategy: str,
        direction: str,
        signal_bar_ts: str,
    ) -> bool:
        with get_conn(self.path) as conn:
            row = conn.execute(
                """
                SELECT 1 FROM paper_signals
                WHERE trade_date=? AND underlying=? AND strategy=? AND direction=?
                  AND signal_bar_ts=? AND status='entered'
                LIMIT 1
                """,
                (trade_date, underlying, strategy, direction, signal_bar_ts),
            ).fetchone()
        return row is not None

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

    def save_day_analysis(self, trade_date: str, analysis: dict[str, Any]) -> None:
        kv_set(f"paper_day_analysis_{trade_date}", analysis, self.path)
        try:
            self.ledger.save_day_analysis(trade_date, analysis, self.all_trades())
        except OSError:
            pass

    def history(self) -> dict[str, Any]:
        trades = self.all_trades()
        analysis_by_day: dict[str, dict[str, Any]] = {}
        dates = {str(row.get("trade_date") or "") for row in trades if row.get("trade_date")}
        ledger_days = {}
        if database_backend() != "postgres" and self._ledger_available():
            ledger_days = self.ledger.load().get("days") or {}
        for trade_date in dates | set(ledger_days):
            stored = kv_get(f"paper_day_analysis_{trade_date}", None, self.path)
            if isinstance(stored, dict):
                analysis_by_day[trade_date] = stored
            else:
                analysis_by_day[trade_date] = (ledger_days.get(trade_date) or {}).get("analysis") or {}
        payload = history_from_trades(trades, analysis_by_day)
        try:
            self.ledger.save_history(trades, analysis_by_day)
        except OSError:
            pass
        return payload

    def _sync_ledger(self) -> None:
        try:
            self.ledger.save_history(self.all_trades())
        except OSError:
            pass

    def _record_meta(self) -> None:
        record_journal_meta(self.all_trades(), self.path)

    def _ledger_available(self) -> bool:
        try:
            return self.ledger.history_path.exists()
        except OSError:
            return False

    def _restore_from_ledger(self) -> None:
        if database_backend() == "postgres":
            return
        existing = {row["trade_id"] for row in self.all_trades()}
        restored = 0
        for row in self.ledger.restore_rows():
            trade_id = row.get("trade_id")
            if not trade_id or trade_id in existing:
                continue
            research = {
                "thesis": row.get("thesis"),
                "invalidation": row.get("invalidation"),
                "quality": row.get("quality") or {},
                "risk": row.get("risk") or {},
            }
            with get_conn(self.path) as conn:
                conn.execute(
                    """
                    INSERT INTO paper_trades (
                        trade_id, trade_date, instrument, side, setup, quantity, entry,
                        stop_loss, target, exit_price, pnl, status, exit_reason,
                        research_json, opened_at, closed_at, flags
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        trade_id,
                        row.get("trade_date"),
                        row.get("instrument"),
                        row.get("side"),
                        row.get("setup"),
                        int(row.get("quantity") or 0),
                        float(row.get("entry") or 0),
                        float(row.get("stop_loss") or 0),
                        float(row.get("target") or 0),
                        row.get("exit_price"),
                        row.get("pnl"),
                        row.get("status") or "closed",
                        row.get("exit_reason"),
                        json.dumps(research, default=str),
                        row.get("opened_at") or now_ist().isoformat(),
                        row.get("closed_at"),
                        row.get("flags"),
                    ),
                )
            restored += 1
        if restored:
            self._sync_ledger()
            self._record_meta()
