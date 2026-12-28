"""L0 research pipeline: watchlist, regime, event cards, sourced daily report."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

from trader.agents.analysts import (
    DevilsAdvocate,
    MacroSectorAnalyst,
    NewsEventAnalyst,
    TechnicalAnalyst,
    UniverseScreener,
)
from trader.clock import now_ist
from trader.data.news import NewsIngestor
from trader.db import get_conn, init_db
from trader.strategy.setups import Bar


class ResearchPipeline:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        init_db(path)
        self.screener = UniverseScreener()
        self.technical = TechnicalAnalyst()
        self.news = NewsEventAnalyst()
        self.macro = MacroSectorAnalyst()
        self.devil = DevilsAdvocate()
        self.ingestor = NewsIngestor(path)

    def run(
        self,
        trade_date: str,
        bars_by_symbol: dict[str, list[Bar]] | None = None,
        nifty_change_pct: float | None = None,
    ) -> dict:
        watchlist = self.screener.screen(trade_date)
        news_items = self.ingestor.recent(30)
        cards = self.news.cards(news_items)
        high_event = any(c.materiality == "material" for c in cards)
        regime = self.macro.regime(trade_date, nifty_change_pct, high_event=high_event)
        views = []
        bars_by_symbol = bars_by_symbol or {}
        for item in watchlist.items:
            if item.instrument in bars_by_symbol:
                views.append(self.technical.view(item.instrument, bars_by_symbol[item.instrument]).model_dump())
        report = {
            "report_id": str(uuid4()),
            "trade_date": trade_date,
            "created_at": now_ist().isoformat(),
            "watchlist": watchlist.model_dump(),
            "regime": regime.model_dump(),
            "event_cards": [c.model_dump(mode="json") for c in cards],
            "technical_views": views,
            "sources": sorted(
                set(watchlist.sources + regime.sources + [s for c in cards for s in c.sources])
            ),
            "notes": "L0 research only. No orders are placed from this report.",
        }
        with get_conn(self.path) as conn:
            conn.execute(
                "INSERT INTO research_reports (id, trade_date, payload, created_at) VALUES (?, ?, ?, ?)",
                (report["report_id"], trade_date, json.dumps(report, default=str), report["created_at"]),
            )
            for card in cards:
                conn.execute(
                    """
                    INSERT INTO event_cards (id, payload, created_at) VALUES (?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        payload=excluded.payload,
                        created_at=excluded.created_at
                    """,
                    (card.card_id, card.model_dump_json(), card.created_at.isoformat()),
                )
        return report

    def latest_report(self) -> dict | None:
        with get_conn(self.path) as conn:
            row = conn.execute(
                "SELECT payload FROM research_reports ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
        return json.loads(row["payload"]) if row else None

    def report_on(self, trade_date: str) -> dict | None:
        with get_conn(self.path) as conn:
            row = conn.execute(
                "SELECT payload FROM research_reports WHERE trade_date=? ORDER BY created_at DESC LIMIT 1",
                (trade_date,),
            ).fetchone()
        return json.loads(row["payload"]) if row else None

    def update_report(self, report: dict) -> None:
        report_id = report.get("report_id") or str(uuid4())
        trade_date = str(report.get("trade_date") or now_ist().date().isoformat())
        created_at = str(report.get("created_at") or now_ist().isoformat())
        payload = dict(report)
        payload["report_id"] = report_id
        payload["trade_date"] = trade_date
        payload["created_at"] = created_at
        with get_conn(self.path) as conn:
            conn.execute(
                """
                INSERT INTO research_reports (id, trade_date, payload, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    trade_date=excluded.trade_date,
                    payload=excluded.payload,
                    created_at=excluded.created_at
                """,
                (report_id, trade_date, json.dumps(payload, default=str), created_at),
            )
