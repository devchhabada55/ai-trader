from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


class FakeKite:
    def __init__(self) -> None:
        self.access_token = None
        self.placed = []

    def login_url(self) -> str:
        return "https://kite.zerodha.com/connect/login?fake=1"

    def generate_session(self, request_token: str, api_secret: str) -> dict:
        if request_token != "good-token":
            raise RuntimeError("bad request token")
        return {"access_token": "access-xyz", "user_id": "AB1234"}

    def set_access_token(self, access_token: str) -> None:
        self.access_token = access_token

    def holdings(self) -> list[dict]:
        return [{"tradingsymbol": "INFY", "quantity": 2, "average_price": 1500, "last_price": 1510}]

    def positions(self) -> dict:
        return {"net": [], "day": []}

    def quote(self, instruments: list[str]) -> dict:
        out = {}
        for instrument in instruments:
            last = 120.0 if str(instrument).startswith("NFO:") else 1512.5
            out[instrument] = {
                "last_price": last,
                "ohlc": {"open": last, "high": last + 4, "low": last - 3, "close": last},
                "volume": 100000,
            }
        return out

    def ltp(self, instruments: list[str]) -> dict:
        return {instruments[0]: {"last_price": 1512.5}}

    def instruments(self, exchange: str | None = None) -> list[dict]:
        rows = [
            {
                "instrument_token": 408065,
                "exchange": "NSE",
                "tradingsymbol": "INFY",
                "name": "INFOSYS",
                "instrument_type": "EQ",
                "segment": "NSE",
                "lot_size": 1,
                "tick_size": 0.05,
            },
            {
                "instrument_token": 123,
                "exchange": "NFO",
                "tradingsymbol": "NIFTY26D2325900CE",
                "name": "NIFTY",
                "instrument_type": "CE",
                "segment": "NFO-OPT",
                "lot_size": 65,
                "tick_size": 0.05,
                "expiry": "2026-12-23",
                "strike": 25900,
            },
        ]
        if exchange:
            return [r for r in rows if r["exchange"] == exchange]
        return rows

    def historical_data(self, instrument_token, from_date, to_date, interval):
        start = datetime(2026, 12, 21, 9, 15, tzinfo=IST)
        bars = []
        price = 1500.0
        for i in range(20):
            ts = start + timedelta(minutes=5 * i)
            bars.append(
                {
                    "date": ts,
                    "open": price,
                    "high": price + 4,
                    "low": price - 3,
                    "close": price + 1,
                    "volume": 10000 + i * 100,
                }
            )
            price += 1
        return bars

    def place_order(self, **kwargs) -> str:
        self.placed.append(kwargs)
        return "live-1"

    def cancel_order(self, variety: str, order_id: str) -> str:
        return order_id

    def orders(self) -> list[dict]:
        return []
