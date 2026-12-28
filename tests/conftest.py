from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from cryptography.fernet import Fernet

from trader.config import reload_settings
from trader.db import init_db
from trader.paper.account import initialize_paper_account

IST = ZoneInfo("Asia/Kolkata")


@pytest.fixture(autouse=True)
def sqlite_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_BACKEND", "sqlite")
    monkeypatch.delenv("DATABASE_URL", raising=False)


@pytest.fixture()
def tmp_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db = tmp_path / "trader.db"
    monkeypatch.setenv("SESSION_ENCRYPTION_KEY", Fernet.generate_key().decode("utf-8"))
    monkeypatch.setenv("TRADER_DB_PATH", str(db))
    monkeypatch.setenv("DATABASE_BACKEND", "sqlite")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("DASHBOARD_USERNAME", "admin")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "change-me")
    monkeypatch.setenv("PAPER_SESSION_ENABLED", "false")
    reload_settings()
    init_db(db)
    initialize_paper_account(100_000, db)
    return db


@pytest.fixture()
def ist_now() -> datetime:
    return datetime(2026, 12, 21, 10, 0, tzinfo=IST)
