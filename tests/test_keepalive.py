from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from trader.config import data_dir
from trader.ops.keepalive import should_ping

IST = ZoneInfo("Asia/Kolkata")


def test_keepalive_runs_during_cash_session():
    assert should_ping(datetime(2026, 12, 21, 9, 15, tzinfo=IST)) is True
    assert should_ping(datetime(2026, 12, 21, 15, 30, tzinfo=IST)) is True


def test_keepalive_stops_after_session_and_on_weekend():
    assert should_ping(datetime(2026, 12, 21, 8, 0, tzinfo=IST)) is False
    assert should_ping(datetime(2026, 12, 21, 16, 0, tzinfo=IST)) is False
    assert should_ping(datetime(2026, 12, 20, 11, 0, tzinfo=IST)) is False


def test_installed_layout_still_loads_repo_config(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    from trader.config import DEFAULT_SYMBOLS, UniverseConfig, reload_settings

    settings = reload_settings()
    assert settings.universe.default_symbols
    assert "NSE:NIFTY 50" in settings.universe.default_symbols
    assert "NSE:NIFTY BANK" in settings.universe.default_symbols
    empty = UniverseConfig()
    assert empty.default_symbols == DEFAULT_SYMBOLS


def test_data_dir_falls_back_when_configured_path_is_unwritable(monkeypatch, tmp_path):
    blocked = tmp_path / "blocked"
    blocked.write_text("not-a-dir", encoding="utf-8")
    monkeypatch.setenv("TRADER_DATA_DIR", str(blocked))
    path = data_dir()
    assert path == Path(__file__).resolve().parents[1] / "data"
    assert path.exists()
