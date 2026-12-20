"""Keep a free Render web service awake through the cash session.

Render free instances sleep after 15 minutes without inbound HTTP. A periodic
GET to the public /health URL counts as inbound traffic and keeps paper
trading alive until the flatten window.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, time as dt_time

import httpx

from trader.clock import now_ist
from trader.config import get_settings
from trader.data.calendar import TradingCalendar

log = logging.getLogger(__name__)

KEEPALIVE_START = dt_time(8, 30)
KEEPALIVE_END = dt_time(15, 45)
PING_SECONDS = 8 * 60


def public_base_url() -> str:
    settings = get_settings()
    return (
        os.getenv("RENDER_EXTERNAL_URL")
        or settings.env.public_base_url
        or ""
    ).rstrip("/")


def keepalive_enabled() -> bool:
    flag = os.getenv("KEEPALIVE_ENABLED", "").strip().lower()
    if flag in {"0", "false", "no"}:
        return False
    if flag in {"1", "true", "yes"}:
        return True
    return bool(os.getenv("RENDER"))


def should_ping(now: datetime | None = None) -> bool:
    ts = now_ist(now)
    if not TradingCalendar().is_trading_day(ts.date()):
        return False
    return KEEPALIVE_START <= ts.time() <= KEEPALIVE_END


def ping_health(base_url: str | None = None) -> bool:
    url = (base_url or public_base_url()).rstrip("/")
    if not url:
        return False
    response = httpx.get(f"{url}/health", timeout=20.0, follow_redirects=True)
    response.raise_for_status()
    return True


def start_keepalive() -> None:
    if not keepalive_enabled():
        return
    thread = threading.Thread(target=_loop, name="render-keepalive", daemon=True)
    thread.start()
    log.info("Render keep-alive started")


def _loop() -> None:
    while True:
        try:
            if should_ping():
                ping_health()
                log.info("Keep-alive ping sent")
        except Exception:
            log.exception("Keep-alive ping failed")
        time.sleep(PING_SECONDS)
