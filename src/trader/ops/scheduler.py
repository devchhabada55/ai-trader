"""Nightly and pre-market jobs. Failures are logged and surfaced to the dashboard."""

from __future__ import annotations

import logging
from datetime import datetime

from trader.agents.pipeline import ResearchPipeline
from trader.clock import now_ist
from trader.data.calendar import TradingCalendar
from trader.data.instruments import InstrumentStore
from trader.data.news import NewsIngestor
from trader.db import audit, kv_set
from trader.execution.kite_client import KiteGateway

log = logging.getLogger(__name__)


def refresh_instruments(gateway: KiteGateway | None = None, force: bool = False) -> dict:
    gateway = gateway or KiteGateway()
    store = InstrumentStore()
    result = store.refresh_if_needed(gateway.instruments, force=force)
    if not result.get("ok"):
        audit("job_failure", {"job": "instruments", "error": result.get("error")})
    return result


def refresh_news() -> dict:
    result = NewsIngestor().refresh()
    failed = [u for u, n in result.items() if n < 0]
    kv_set("news_refresh", {"result": result, "at": now_ist().isoformat()})
    if failed:
        audit("job_failure", {"job": "news", "failed": failed})
    return {"ok": not failed, "result": result}


def run_l0_report(nifty_change_pct: float | None = None) -> dict:
    calendar = TradingCalendar()
    trade_date = calendar.session_date().isoformat()
    report = ResearchPipeline().run(trade_date, nifty_change_pct=nifty_change_pct)
    kv_set("l0_report", {"id": report["report_id"], "at": now_ist().isoformat()})
    return report


def nightly() -> dict:
    started = datetime.now().isoformat()
    news = refresh_news()
    report = run_l0_report()
    payload = {"started": started, "news": news, "report_id": report["report_id"]}
    audit("nightly", payload)
    return payload
