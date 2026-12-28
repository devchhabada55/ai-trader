"""Day-wise paper history files: trades, P&L, and analysis."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

from trader.clock import now_ist
from trader.config import data_dir, db_path


def ledger_dir(db: Path | None = None) -> Path:
    root = db.parent if db is not None else db_path().parent
    if not root.exists():
        root = data_dir()
    path = root / "ledger"
    path.mkdir(parents=True, exist_ok=True)
    (path / "days").mkdir(parents=True, exist_ok=True)
    return path


class PaperLedger:
    def __init__(self, db: Path | None = None) -> None:
        self.db = db
        self.root = ledger_dir(db)
        self.history_path = self.root / "paper_history.json"
        self.csv_path = self.root / "paper_history.csv"

    def load(self) -> dict[str, Any]:
        if not self.history_path.exists():
            return {"updated_at": None, "pnl_total": 0.0, "days": {}}
        try:
            return json.loads(self.history_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"updated_at": None, "pnl_total": 0.0, "days": {}}

    def day_path(self, trade_date: str) -> Path:
        return self.root / "days" / f"{trade_date}.json"

    def save_history(self, trades: list[dict[str, Any]], analysis_by_day: dict[str, dict] | None = None) -> dict[str, Any]:
        current = self.load()
        days: dict[str, Any] = dict(current.get("days") or {})
        grouped: dict[str, list[dict[str, Any]]] = {}
        for trade in trades:
            grouped.setdefault(str(trade["trade_date"]), []).append(_public_trade(trade))
        analysis_by_day = analysis_by_day or {}
        for trade_date, rows in grouped.items():
            previous = days.get(trade_date) or {}
            days[trade_date] = _day_payload(
                trade_date,
                rows,
                analysis_by_day.get(trade_date) or previous.get("analysis") or {},
            )
            self.day_path(trade_date).write_text(
                json.dumps(days[trade_date], indent=2, default=str),
                encoding="utf-8",
            )
        for trade_date, analysis in analysis_by_day.items():
            previous = days.get(trade_date) or _day_payload(trade_date, [], analysis)
            previous["analysis"] = analysis
            days[trade_date] = previous
            self.day_path(trade_date).write_text(
                json.dumps(previous, indent=2, default=str),
                encoding="utf-8",
            )
        payload = {
            "updated_at": now_ist().isoformat(),
            "pnl_total": round(sum(float(day.get("pnl") or 0) for day in days.values()), 2),
            "days": dict(sorted(days.items())),
        }
        self.history_path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
        self._write_csv(trades)
        return payload

    def save_day_analysis(self, trade_date: str, analysis: dict[str, Any], trades: list[dict[str, Any]]) -> dict[str, Any]:
        return self.save_history(trades, {trade_date: analysis})

    def restore_rows(self) -> list[dict[str, Any]]:
        history = self.load()
        rows: list[dict[str, Any]] = []
        for day in (history.get("days") or {}).values():
            rows.extend(day.get("trades") or [])
        return rows

    def _write_csv(self, trades: list[dict[str, Any]]) -> None:
        fields = [
            "trade_date",
            "trade_id",
            "instrument",
            "side",
            "setup",
            "quantity",
            "entry",
            "exit_price",
            "stop_loss",
            "target",
            "pnl",
            "status",
            "exit_reason",
            "flags",
            "opened_at",
            "closed_at",
            "thesis",
        ]
        with self.csv_path.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=fields)
            writer.writeheader()
            for trade in trades:
                public = _public_trade(trade)
                writer.writerow({key: public.get(key, "") for key in fields})


def _public_trade(trade: dict[str, Any]) -> dict[str, Any]:
    research = trade.get("research")
    if research is None and trade.get("research_json"):
        try:
            research = json.loads(trade["research_json"])
        except (TypeError, json.JSONDecodeError):
            research = {}
    research = research or {}
    quality = research.get("quality") or {}
    return {
        "trade_id": trade.get("trade_id"),
        "trade_date": trade.get("trade_date"),
        "instrument": trade.get("instrument"),
        "side": trade.get("side"),
        "setup": trade.get("setup"),
        "quantity": trade.get("quantity"),
        "entry": trade.get("entry"),
        "exit_price": trade.get("exit_price"),
        "stop_loss": trade.get("stop_loss"),
        "target": trade.get("target"),
        "pnl": trade.get("pnl"),
        "status": trade.get("status"),
        "exit_reason": trade.get("exit_reason"),
        "flags": trade.get("flags"),
        "opened_at": trade.get("opened_at"),
        "closed_at": trade.get("closed_at"),
        "thesis": research.get("thesis") or trade.get("thesis") or "",
        "invalidation": research.get("invalidation") or trade.get("invalidation") or "",
        "quality": quality,
        "risk": research.get("risk") or trade.get("risk") or {},
        "analysis": {
            "reward_risk": quality.get("reward_risk"),
            "regime": quality.get("regime"),
            "technical": quality.get("technical"),
            "afternoon_plan": quality.get("afternoon_plan"),
            "reasons": quality.get("reasons") or [],
            "objections": quality.get("objections") or [],
        },
    }


def history_from_trades(
    trades: list[dict[str, Any]],
    analysis_by_day: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for trade in trades:
        grouped.setdefault(str(trade["trade_date"]), []).append(_public_trade(trade))
    analysis_by_day = analysis_by_day or {}
    days = {
        trade_date: _day_payload(trade_date, rows, analysis_by_day.get(trade_date) or {})
        for trade_date, rows in grouped.items()
    }
    for trade_date, analysis in analysis_by_day.items():
        if trade_date not in days:
            days[trade_date] = _day_payload(trade_date, [], analysis)
    return {
        "updated_at": now_ist().isoformat(),
        "pnl_total": round(sum(float(day.get("pnl") or 0) for day in days.values()), 2),
        "days": dict(sorted(days.items())),
    }


def _day_payload(trade_date: str, trades: list[dict[str, Any]], analysis: dict[str, Any]) -> dict[str, Any]:
    closed = [row for row in trades if row.get("status") == "closed"]
    pnl = round(sum(float(row.get("pnl") or 0) for row in closed), 2)
    wins = sum(1 for row in closed if float(row.get("pnl") or 0) > 0)
    losses = sum(1 for row in closed if float(row.get("pnl") or 0) < 0)
    return {
        "trade_date": trade_date,
        "pnl": pnl,
        "trades_count": len(trades),
        "closed_count": len(closed),
        "wins": wins,
        "losses": losses,
        "open_count": sum(1 for row in trades if row.get("status") == "open"),
        "analysis": analysis,
        "trades": trades,
    }
