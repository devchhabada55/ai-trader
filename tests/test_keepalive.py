from datetime import datetime
from zoneinfo import ZoneInfo

from trader.ops.keepalive import should_ping

IST = ZoneInfo("Asia/Kolkata")


def test_keepalive_runs_during_cash_session():
    assert should_ping(datetime(2026, 12, 21, 9, 15, tzinfo=IST)) is True
    assert should_ping(datetime(2026, 12, 21, 15, 30, tzinfo=IST)) is True


def test_keepalive_stops_after_session_and_on_weekend():
    assert should_ping(datetime(2026, 12, 21, 8, 0, tzinfo=IST)) is False
    assert should_ping(datetime(2026, 12, 21, 16, 0, tzinfo=IST)) is False
    assert should_ping(datetime(2026, 12, 20, 11, 0, tzinfo=IST)) is False
