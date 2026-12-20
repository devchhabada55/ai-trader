"""NSE trading calendar. Weekends plus a bundled holiday list, with optional file override."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

from trader.clock import now_ist
from trader.config import ROOT, data_dir

# NSE equity holidays commonly published for 2026. Confirm against the exchange circular.
NSE_HOLIDAYS_2026 = {
    date(2026, 1, 26),
    date(2026, 3, 3),
    date(2026, 3, 26),
    date(2026, 3, 31),
    date(2026, 4, 3),
    date(2026, 4, 14),
    date(2026, 5, 1),
    date(2026, 5, 28),
    date(2026, 6, 26),
    date(2026, 9, 14),
    date(2026, 10, 2),
    date(2026, 10, 20),
    date(2026, 11, 10),
    date(2026, 11, 24),
    date(2026, 12, 25),
}


class TradingCalendar:
    def __init__(self, holidays: set[date] | None = None, holiday_file: Path | None = None) -> None:
        self.holidays = set(holidays or NSE_HOLIDAYS_2026)
        path = holiday_file or (data_dir() / "nse_holidays.txt")
        if not path.exists():
            alt = ROOT / "plan" / "nse_holidays.txt"
            path = alt if alt.exists() else path
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith("#"):
                    self.holidays.add(date.fromisoformat(line))

    def is_holiday(self, day: date) -> bool:
        return day.weekday() >= 5 or day in self.holidays

    def is_trading_day(self, day: date | None = None) -> bool:
        d = day or now_ist().date()
        return not self.is_holiday(d)

    def session_date(self, now: datetime | None = None) -> date:
        return now_ist(now).date()
