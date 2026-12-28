"""NSE session clock in Asia/Kolkata."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from trader.config import SessionConfig, get_settings

IST = ZoneInfo("Asia/Kolkata")


def parse_hhmm(value: str) -> time:
    hour, minute = value.split(":")
    return time(int(hour), int(minute))


def now_ist(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(IST)
    if now.tzinfo is None:
        return now.replace(tzinfo=IST)
    return now.astimezone(IST)


def combine(day: date, hhmm: str) -> datetime:
    return datetime.combine(day, parse_hhmm(hhmm), tzinfo=IST)


@dataclass(frozen=True)
class SessionClock:
    cfg: SessionConfig

    def at(self, now: datetime | None = None) -> datetime:
        return now_ist(now)

    def is_weekday(self, now: datetime | None = None) -> bool:
        return self.at(now).weekday() < 5

    def market_open(self, now: datetime | None = None) -> bool:
        ts = self.at(now)
        if not self.is_weekday(ts):
            return False
        t = ts.time()
        return parse_hhmm(self.cfg.market_open) <= t < parse_hhmm(self.cfg.market_close)

    def can_enter(self, now: datetime | None = None) -> bool:
        ts = self.at(now)
        if not self.market_open(ts):
            return False
        t = ts.time()
        return parse_hhmm(self.cfg.first_entry) <= t <= parse_hhmm(self.cfg.last_entry)

    def is_afternoon(self, now: datetime | None = None) -> bool:
        ts = self.at(now)
        return ts.time() >= parse_hhmm(self.cfg.afternoon_analysis)

    def should_flatten_cash(self, now: datetime | None = None) -> bool:
        ts = self.at(now)
        return self.is_weekday(ts) and ts.time() >= parse_hhmm(self.cfg.flatten_cash)

    def should_flatten_options(self, now: datetime | None = None) -> bool:
        ts = self.at(now)
        return self.is_weekday(ts) and ts.time() >= parse_hhmm(self.cfg.flatten_options)

    def token_expiry_for_login(self, login_at: datetime | None = None) -> datetime:
        ts = self.at(login_at)
        expiry_today = combine(ts.date(), self.cfg.token_expiry)
        if ts < expiry_today:
            return expiry_today
        return expiry_today + timedelta(days=1)

    def token_valid(self, expires_at: datetime, now: datetime | None = None) -> bool:
        return self.at(now) < now_ist(expires_at)


def get_clock() -> SessionClock:
    return SessionClock(get_settings().session)
