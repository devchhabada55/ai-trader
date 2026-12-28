from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


def book(
    last: float,
    bid: float | None = None,
    ask: float | None = None,
    ts: datetime | None = None,
) -> dict:
    px = float(last)
    payload = {
        "last": px,
        "last_price": px,
        "bid": px if bid is None else float(bid),
        "ask": px if ask is None else float(ask),
    }
    if ts is not None:
        payload["timestamp"] = ts.isoformat()
    return payload


def seed_nfo_contract(
    store,
    instrument: str,
    *,
    lot_size: int,
    expiry: str,
    token: int,
    strike: float = 0.0,
) -> None:
    """Insert one validated NFO row for tests. Production never uses this helper."""
    exchange, symbol = instrument.split(":", 1)
    name = "BANKNIFTY" if symbol.startswith("BANKNIFTY") else "NIFTY"
    opt_type = "PE" if symbol.endswith("PE") else ("CE" if symbol.endswith("CE") else "FUT")
    existing = []
    try:
        existing = [
            row
            for row in (
                store.nifty_options()
                + store.banknifty_options()
                + store.nifty_futures()
                + store.banknifty_futures()
            )
        ]
    except Exception:
        existing = []
    rows = [
        {
            "instrument_token": 1,
            "exchange": "NSE",
            "tradingsymbol": "NIFTY 50",
            "name": "NIFTY 50",
            "instrument_type": "EQ",
            "segment": "INDICES",
            "lot_size": 1,
            "tick_size": 0.05,
            "expiry": None,
            "strike": 0.0,
        },
        {
            "instrument_token": 2,
            "exchange": "NSE",
            "tradingsymbol": "NIFTY BANK",
            "name": "NIFTY BANK",
            "instrument_type": "EQ",
            "segment": "INDICES",
            "lot_size": 1,
            "tick_size": 0.05,
            "expiry": None,
            "strike": 0.0,
        },
    ]
    seen = {("NSE", "NIFTY 50"), ("NSE", "NIFTY BANK")}
    for row in existing:
        key = (row.get("exchange"), row.get("tradingsymbol"))
        if key not in seen:
            rows.append(row)
            seen.add(key)
    if (exchange, symbol) not in seen:
        rows.append(
            {
                "instrument_token": token,
                "exchange": exchange,
                "tradingsymbol": symbol,
                "name": name,
                "instrument_type": opt_type,
                "segment": "NFO-OPT" if opt_type in {"CE", "PE"} else "NFO-FUT",
                "lot_size": lot_size,
                "tick_size": 0.05,
                "expiry": expiry,
                "strike": strike,
            }
        )
    store.replace_all(rows)


def seed_common_paper_contracts(store) -> None:
    seed_nfo_contract(store, "NFO:NIFTY26D2225750CE", lot_size=65, expiry="2026-12-22", token=11, strike=25750)
    seed_nfo_contract(store, "NFO:NIFTY26D2225750PE", lot_size=65, expiry="2026-12-22", token=12, strike=25750)
    seed_nfo_contract(store, "NFO:NIFTY26D2225800CE", lot_size=65, expiry="2026-12-22", token=13, strike=25800)
    seed_nfo_contract(store, "NFO:BANKNIFTY26DEC52000CE", lot_size=30, expiry="2026-12-29", token=21, strike=52000)
    seed_nfo_contract(store, "NFO:BANKNIFTY26DEC52000PE", lot_size=30, expiry="2026-12-29", token=22, strike=52000)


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
                "timestamp": datetime.now(IST).isoformat(),
                "ohlc": {"open": last, "high": last + 4, "low": last - 3, "close": last},
                "volume": 100000,
                "depth": {
                    "buy": [{"price": last - 0.05, "quantity": 65, "orders": 1}],
                    "sell": [{"price": last + 0.05, "quantity": 65, "orders": 1}],
                },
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
            {
                "instrument_token": 256265,
                "exchange": "NSE",
                "tradingsymbol": "NIFTY 50",
                "name": "NIFTY 50",
                "instrument_type": "EQ",
                "segment": "INDICES",
                "lot_size": 1,
                "tick_size": 0.05,
            },
            {
                "instrument_token": 260105,
                "exchange": "NSE",
                "tradingsymbol": "NIFTY BANK",
                "name": "NIFTY BANK",
                "instrument_type": "EQ",
                "segment": "INDICES",
                "lot_size": 1,
                "tick_size": 0.05,
            },
            {
                "instrument_token": 501,
                "exchange": "NFO",
                "tradingsymbol": "NIFTY26DECFUT",
                "name": "NIFTY",
                "instrument_type": "FUT",
                "segment": "NFO-FUT",
                "lot_size": 65,
                "tick_size": 0.05,
                "expiry": "2026-12-31",
            },
            {
                "instrument_token": 502,
                "exchange": "NFO",
                "tradingsymbol": "NIFTY27JANFUT",
                "name": "NIFTY",
                "instrument_type": "FUT",
                "segment": "NFO-FUT",
                "lot_size": 65,
                "tick_size": 0.05,
                "expiry": "2027-01-28",
            },
            {
                "instrument_token": 601,
                "exchange": "NFO",
                "tradingsymbol": "BANKNIFTY26DECFUT",
                "name": "BANKNIFTY",
                "instrument_type": "FUT",
                "segment": "NFO-FUT",
                "lot_size": 30,
                "tick_size": 0.05,
                "expiry": "2026-12-31",
            },
            {
                "instrument_token": 602,
                "exchange": "NFO",
                "tradingsymbol": "BANKNIFTY27JANFUT",
                "name": "BANKNIFTY",
                "instrument_type": "FUT",
                "segment": "NFO-FUT",
                "lot_size": 30,
                "tick_size": 0.05,
                "expiry": "2027-01-28",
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
