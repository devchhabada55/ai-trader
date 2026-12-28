from datetime import datetime
from zoneinfo import ZoneInfo

from trader.clock import SessionClock, now_ist
from trader.config import SessionConfig
from trader.execution.session_store import SessionStore

IST = ZoneInfo("Asia/Kolkata")


def test_entry_window_and_flatten():
    clock = SessionClock(SessionConfig())
    assert clock.can_enter(datetime(2026, 12, 21, 9, 20, tzinfo=IST)) is False
    assert clock.can_enter(datetime(2026, 12, 21, 10, 0, tzinfo=IST)) is True
    assert clock.can_enter(datetime(2026, 12, 21, 14, 50, tzinfo=IST)) is False
    assert clock.should_flatten_cash(datetime(2026, 12, 21, 15, 10, tzinfo=IST)) is True
    assert clock.should_flatten_options(datetime(2026, 12, 21, 15, 15, tzinfo=IST)) is True
    assert clock.is_afternoon(datetime(2026, 12, 21, 11, 29, tzinfo=IST)) is False
    assert clock.is_afternoon(datetime(2026, 12, 21, 11, 30, tzinfo=IST)) is True


def test_token_expires_next_6am():
    clock = SessionClock(SessionConfig())
    login = datetime(2026, 12, 21, 8, 30, tzinfo=IST)
    expiry = clock.token_expiry_for_login(login)
    assert expiry == datetime(2026, 12, 22, 6, 0, tzinfo=IST)


def test_session_store_encrypts_token(tmp_db):
    store = SessionStore(tmp_db)
    store.save("secret-token", "AB1234", login_at=now_ist())
    loaded = store.load()
    assert loaded is not None
    assert loaded["access_token"] == "secret-token"
    assert loaded["user_id"] == "AB1234"
