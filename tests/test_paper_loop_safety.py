"""Paper-loop startup safety. Does not run the live paper trading loop."""

from __future__ import annotations

import threading
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from trader.execution.kite_client import KiteGateway
from trader.execution.paper import PaperBroker
from trader.execution.session_store import SessionStore
from trader.interfaces.app import create_app
from trader.paper.journal import PaperJournal
from trader.paper.session import PaperSession
from tests.fakes import FakeKite


def _wait_loop(self) -> None:
    while not self._stop.is_set():
        self._stop.wait(0.05)


def test_start_background_does_not_create_duplicate_loops(tmp_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(PaperSession, "_loop", _wait_loop)
    first = PaperSession(paper=PaperBroker(100_000), journal=PaperJournal(tmp_db))
    second = PaperSession(paper=PaperBroker(100_000), journal=PaperJournal(tmp_db))
    try:
        first.start_background()
        first.start_background()
        second.start_background()
        time.sleep(0.1)
        alive = [thread for thread in threading.enumerate() if thread.name == "paper-session" and thread.is_alive()]
        assert len(alive) == 1
        assert first._thread is not None and first._thread.is_alive()
        assert second._thread is None
    finally:
        first.stop()
        second.stop()
        if first._thread is not None:
            first._thread.join(timeout=1)


def test_postgres_init_failure_prevents_paper_loop(tmp_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    started = {"count": 0}

    def boom() -> None:
        raise RuntimeError("PostgreSQL connection failed")

    def track(self) -> None:
        started["count"] += 1

    monkeypatch.setattr("trader.interfaces.app.init_db", boom)
    monkeypatch.setattr(PaperSession, "start_background", track)
    with pytest.raises(RuntimeError, match="paper loop was not started"):
        create_app(start_paper_loop=True)
    assert started["count"] == 0


def test_create_app_starts_at_most_one_loop(tmp_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(PaperSession, "_loop", _wait_loop)
    store = SessionStore(tmp_db)
    gateway = KiteGateway(kite=FakeKite(), store=store)
    paper = PaperSession(kite=gateway, paper=PaperBroker(100_000), journal=PaperJournal(tmp_db))
    app = create_app(gateway=gateway, paper_session=paper, start_paper_loop=True)
    try:
        paper.start_background()
        client = TestClient(app)
        assert client.get("/health").status_code == 200
        assert client.get("/health").status_code == 200
        alive = [thread for thread in threading.enumerate() if thread.name == "paper-session" and thread.is_alive()]
        assert len(alive) == 1
    finally:
        paper.stop()
        if paper._thread is not None:
            paper._thread.join(timeout=1)


def test_live_step_shows_loading_once_kite_session_exists(tmp_db: Path) -> None:
    store = SessionStore(tmp_db)
    now = datetime(2026, 12, 29, 12, 30, tzinfo=ZoneInfo("Asia/Kolkata"))
    store.save("token", "UPP237", login_at=now)
    gateway = KiteGateway(kite=FakeKite(), store=store)
    session = PaperSession(kite=gateway, paper=PaperBroker(100_000), journal=PaperJournal(tmp_db))

    def boom(*_args, **_kwargs):
        assert session.status == "loading_market_data"
        raise RuntimeError("quotes unavailable")

    session._load_market = boom  # type: ignore[method-assign]
    snap = session.step(now=now)
    assert snap["status"] == "waiting_for_market_data"
    assert "quotes unavailable" in (snap.get("last_error") or "")


def test_paper_session_uses_paper_broker_not_live_executor(tmp_db: Path) -> None:
    session = PaperSession(paper=PaperBroker(100_000), journal=PaperJournal(tmp_db))
    assert session.paper.__class__.__name__ == "PaperBroker"
    assert not hasattr(session, "live")
