"""Watchlist tick cache. Live WebSocket is optional; REST quotes can seed the cache."""

from __future__ import annotations

import logging
import threading
from datetime import datetime
from typing import Any, Callable

from trader.clock import now_ist

log = logging.getLogger(__name__)


class TickFeed:
    def __init__(self) -> None:
        self._ticks: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()
        self._last_beat: datetime | None = None
        self._ticker: Any = None

    def update(self, instrument: str, tick: dict[str, Any]) -> None:
        with self._lock:
            payload = dict(tick)
            payload["received_at"] = now_ist().isoformat()
            self._ticks[instrument] = payload
            self._last_beat = now_ist()

    def snapshot(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {k: dict(v) for k, v in self._ticks.items()}

    def last_price(self, instrument: str) -> float | None:
        with self._lock:
            tick = self._ticks.get(instrument)
        if not tick:
            return None
        return float(tick.get("last_price") or tick.get("ltp") or 0) or None

    def stale(self, max_age_seconds: float = 10.0) -> bool:
        if self._last_beat is None:
            return True
        return (now_ist() - self._last_beat).total_seconds() > max_age_seconds

    def seed_from_quotes(self, quotes: dict[str, dict[str, Any]]) -> None:
        for instrument, quote in quotes.items():
            self.update(
                instrument,
                {
                    "last_price": quote.get("last_price"),
                    "volume": quote.get("volume"),
                    "ohlc": quote.get("ohlc"),
                    "depth": quote.get("depth"),
                },
            )

    def start_kite_websocket(
        self,
        api_key: str,
        access_token: str,
        tokens: dict[int, str],
        on_error: Callable[[str], None] | None = None,
    ) -> None:
        from kiteconnect import KiteTicker

        ticker = KiteTicker(api_key, access_token)

        def on_ticks(_ws: Any, ticks: list[dict]) -> None:
            for tick in ticks:
                token = tick.get("instrument_token")
                instrument = tokens.get(token)
                if instrument:
                    self.update(instrument, tick)

        def on_connect(ws: Any, _response: Any) -> None:
            ws.subscribe(list(tokens.keys()))
            ws.set_mode(ws.MODE_QUOTE, list(tokens.keys()))
            log.info("Subscribed to %s watchlist tokens", len(tokens))

        def _on_error(_ws: Any, code: Any, reason: Any) -> None:
            msg = f"WebSocket error {code}: {reason}"
            log.error(msg)
            if on_error:
                on_error(msg)

        ticker.on_ticks = on_ticks
        ticker.on_connect = on_connect
        ticker.on_error = _on_error
        self._ticker = ticker
        thread = threading.Thread(target=ticker.connect, kwargs={"threaded": True}, daemon=True)
        thread.start()

    def stop(self) -> None:
        if self._ticker is not None:
            try:
                self._ticker.close()
            except Exception:
                pass
            self._ticker = None
