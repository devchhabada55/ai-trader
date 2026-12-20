"""Thin Kite Connect wrapper. Order methods exist but live placement is gated elsewhere."""

from __future__ import annotations

import logging
from typing import Any, Protocol

from trader.config import get_settings
from trader.execution.session_store import SessionStore

log = logging.getLogger(__name__)


class KiteLike(Protocol):
    def login_url(self) -> str: ...
    def generate_session(self, request_token: str, api_secret: str) -> dict: ...
    def set_access_token(self, access_token: str) -> None: ...
    def holdings(self) -> list[dict]: ...
    def positions(self) -> dict: ...
    def quote(self, instruments: list[str]) -> dict: ...
    def ltp(self, instruments: list[str]) -> dict: ...
    def instruments(self, exchange: str | None = None) -> list[dict]: ...
    def historical_data(self, instrument_token: int, from_date: Any, to_date: Any, interval: str) -> list[dict]: ...
    def place_order(self, **kwargs: Any) -> str: ...
    def cancel_order(self, variety: str, order_id: str) -> str: ...
    def orders(self) -> list[dict]: ...


class KiteGateway:
    def __init__(self, kite: Any | None = None, store: SessionStore | None = None) -> None:
        self.settings = get_settings()
        self.store = store or SessionStore()
        self._kite = kite
        self._restore()

    def _client(self) -> Any:
        if self._kite is not None:
            return self._kite
        if not self.settings.env.kite_api_key:
            raise RuntimeError("KITE_API_KEY is not configured")
        from kiteconnect import KiteConnect

        self._kite = KiteConnect(api_key=self.settings.env.kite_api_key)
        self._restore()
        return self._kite

    def _restore(self) -> None:
        session = self.store.load()
        if session and self._kite is not None:
            self._kite.set_access_token(session["access_token"])

    def configured(self) -> bool:
        return bool(self.settings.env.kite_api_key and self.settings.env.kite_api_secret)

    def login_url(self) -> str:
        return self._client().login_url()

    def complete_login(self, request_token: str) -> dict:
        data = self._client().generate_session(
            request_token, api_secret=self.settings.env.kite_api_secret
        )
        token = data["access_token"]
        self._client().set_access_token(token)
        expires = self.store.save(token, data.get("user_id"))
        log.info("Kite session stored for user %s until %s", data.get("user_id"), expires)
        return {"user_id": data.get("user_id"), "expires_at": expires.isoformat()}

    def require_session(self) -> dict:
        session = self.store.load()
        if not session:
            raise RuntimeError("Kite session missing or expired; log in via the dashboard")
        client = self._client()
        client.set_access_token(session["access_token"])
        return session

    def holdings(self) -> list[dict]:
        self.require_session()
        return list(self._client().holdings())

    def positions(self) -> dict:
        self.require_session()
        return dict(self._client().positions())

    def quote(self, instruments: list[str]) -> dict:
        self.require_session()
        symbols = [item for item in instruments if item]
        if not symbols:
            raise RuntimeError("quote called with an empty instrument list")
        try:
            return dict(self._client().quote(symbols))
        except TypeError as exc:
            if "attribute name must be string" in str(exc):
                raise RuntimeError(
                    "Kite quote failed. Check the watchlist and that this Kite app can read market quotes."
                ) from exc
            raise

    def ltp(self, instruments: list[str]) -> dict:
        self.require_session()
        return dict(self._client().ltp(instruments))

    def instruments(self, exchange: str | None = None) -> list[dict]:
        self.require_session()
        if exchange:
            return list(self._client().instruments(exchange))
        return list(self._client().instruments())

    def historical_data(
        self, instrument_token: int, from_date: Any, to_date: Any, interval: str
    ) -> list[dict]:
        self.require_session()
        return list(
            self._client().historical_data(instrument_token, from_date, to_date, interval)
        )

    def orders(self) -> list[dict]:
        self.require_session()
        return list(self._client().orders())

    def place_order(self, **kwargs: Any) -> str:
        self.require_session()
        return str(self._client().place_order(**kwargs))

    def cancel_order(self, order_id: str, variety: str = "regular") -> str:
        self.require_session()
        return str(self._client().cancel_order(variety=variety, order_id=order_id))
