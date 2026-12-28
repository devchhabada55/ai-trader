"""Historical candle loader with Kite windowing and 3 req/s pacing."""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from trader.clock import now_ist
from trader.config import get_settings
from trader.db import get_conn, init_db

log = logging.getLogger(__name__)

INTERVAL_WINDOWS = {
    "minute": 30,
    "3minute": 90,
    "5minute": 90,
    "10minute": 90,
    "15minute": 180,
    "30minute": 180,
    "60minute": 365,
    "day": 2000,
}

INTERVAL_MINUTES = {
    "minute": 1,
    "3minute": 3,
    "5minute": 5,
    "10minute": 10,
    "15minute": 15,
    "30minute": 30,
    "60minute": 60,
}


def bar_start(ts: datetime) -> datetime:
    return now_ist(ts)


def bar_close_time(ts: datetime, minutes: int = 5) -> datetime:
    return bar_start(ts) + timedelta(minutes=minutes)


def is_bar_complete(ts: datetime, now: datetime, minutes: int = 5) -> bool:
    return bar_close_time(ts, minutes) <= now_ist(now)


def completed_candles(
    rows: list[dict[str, Any]],
    now: datetime,
    interval: str = "5minute",
) -> list[dict[str, Any]]:
    minutes = INTERVAL_MINUTES.get(interval, 5)
    kept = []
    for row in rows:
        ts = row.get("ts") or row.get("date")
        if isinstance(ts, str):
            ts = datetime.fromisoformat(ts)
        if ts is None:
            continue
        if is_bar_complete(ts, now, minutes):
            kept.append(row)
    return kept


class CandleLoader:
    def __init__(
        self,
        historical_fn: Callable[..., list[dict]] | None = None,
        path: Path | None = None,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self.historical_fn = historical_fn
        self.path = path
        self.sleeper = sleeper
        self.settings = get_settings()
        init_db(path)

    def store(self, instrument: str, interval: str, candles: list[dict[str, Any]]) -> int:
        with get_conn(self.path) as conn:
            for c in candles:
                ts = c["date"]
                if isinstance(ts, datetime):
                    ts = ts.isoformat()
                conn.execute(
                    """
                    INSERT INTO candles (instrument, interval, ts, open, high, low, close, volume)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(instrument, interval, ts) DO UPDATE SET
                        open=excluded.open, high=excluded.high, low=excluded.low,
                        close=excluded.close, volume=excluded.volume
                    """,
                    (
                        instrument,
                        interval,
                        str(ts),
                        c["open"],
                        c["high"],
                        c["low"],
                        c["close"],
                        c.get("volume") or 0,
                    ),
                )
        return len(candles)

    def load_range(
        self,
        instrument: str,
        interval: str,
        start: datetime,
        end: datetime,
        completed_only: bool = False,
    ) -> list[dict]:
        with get_conn(self.path) as conn:
            rows = conn.execute(
                """
                SELECT ts, open, high, low, close, volume FROM candles
                WHERE instrument=? AND interval=? AND ts>=? AND ts<=?
                ORDER BY ts
                """,
                (instrument, interval, start.isoformat(), end.isoformat()),
            ).fetchall()
        payload = [dict(r) for r in rows]
        if completed_only:
            return completed_candles(payload, end, interval)
        return payload

    def fetch_and_store(
        self,
        instrument: str,
        instrument_token: int,
        interval: str = "5minute",
        lookback_days: int = 30,
    ) -> int:
        if self.historical_fn is None:
            raise RuntimeError("historical_fn is required to fetch candles")
        window = INTERVAL_WINDOWS.get(interval, 90)
        end = now_ist()
        start = end - timedelta(days=lookback_days)
        total = 0
        cursor = start
        min_interval = 1.0 / max(self.settings.kite.historical_rps, 1)
        while cursor < end:
            chunk_end = min(cursor + timedelta(days=window), end)
            candles = self.historical_fn(instrument_token, cursor, chunk_end, interval)
            total += self.store(instrument, interval, candles)
            cursor = chunk_end
            self.sleeper(min_interval)
        log.info("Fetched %s %s candles for %s", total, interval, instrument)
        return total
