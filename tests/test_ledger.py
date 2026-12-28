from trader.execution.paper import PaperBroker
from trader.interfaces.app import create_app
from trader.paper.journal import PaperJournal
from trader.paper.session import PaperSession
from fastapi.testclient import TestClient

from tests.fakes import FakeKite
from trader.execution.kite_client import KiteGateway
from trader.execution.session_store import SessionStore


def test_ledger_saves_trade_day_pnl_and_analysis(tmp_db):
    journal = PaperJournal(tmp_db)
    journal.open_trade(
        {
            "trade_id": "t1",
            "trade_date": "2026-12-21",
            "instrument": "NFO:NIFTY26D2225750CE",
            "side": "BUY",
            "setup": "momentum_chase",
            "quantity": 65,
            "entry": 100,
            "stop_loss": 95,
            "target": 110,
            "research": {
                "thesis": "Morning momentum chase on Nifty CE.",
                "invalidation": "Premium falls 5%.",
                "quality": {"reward_risk": 2.0, "regime": "strong_bull"},
            },
        }
    )
    journal.close_trade("t1", 110, 650, "target")
    journal.save_day_analysis(
        "2026-12-21",
        {"regime": {"regime": "strong_bull", "nifty_change_pct": 0.8}, "notes": "Morning chase"},
    )
    history = journal.history()
    day = history["days"]["2026-12-21"]
    assert day["pnl"] == 650
    assert day["wins"] == 1
    assert day["trades"][0]["thesis"].startswith("Morning momentum")
    assert journal.ledger.history_path.exists()
    assert journal.ledger.csv_path.exists()
    assert journal.ledger.day_path("2026-12-21").exists()


def test_ledger_restores_trades_into_empty_db(tmp_db):
    journal = PaperJournal(tmp_db)
    journal.open_trade(
        {
            "trade_id": "t2",
            "trade_date": "2026-12-22",
            "instrument": "NFO:BANKNIFTY26DEC52000PE",
            "side": "BUY",
            "setup": "opening_range_breakout",
            "quantity": 30,
            "entry": 200,
            "stop_loss": 190,
            "target": 220,
            "research": {"thesis": "Bank Nifty put breakout."},
        }
    )
    journal.close_trade("t2", 190, -300, "stop")
    from trader.db import get_conn

    with get_conn(tmp_db) as conn:
        conn.execute("DELETE FROM paper_trades")
    restored = PaperJournal(tmp_db)
    rows = restored.trades_on("2026-12-22")
    assert len(rows) == 1
    assert rows[0]["instrument"].endswith("PE")
    assert restored.realized_pnl("2026-12-22") == -300


def test_history_page_shows_saved_day(tmp_db, monkeypatch):
    journal = PaperJournal(tmp_db)
    journal.open_trade(
        {
            "trade_id": "t3",
            "trade_date": "2026-12-21",
            "instrument": "NFO:NIFTY26D2225750CE",
            "side": "BUY",
            "setup": "opening_range_breakout",
            "quantity": 65,
            "entry": 103.5,
            "stop_loss": 98.32,
            "target": 113.85,
            "research": {"thesis": "ORB on ATM CE."},
        }
    )
    journal.close_trade("t3", 113.85, 672.75, "target")
    monkeypatch.setenv("DASHBOARD_USERNAME", "admin")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "change-me")
    from trader.config import reload_settings

    reload_settings()
    store = SessionStore(tmp_db)
    gateway = KiteGateway(kite=FakeKite(), store=store)
    session = PaperSession(kite=gateway, paper=PaperBroker(100_000), journal=journal)
    client = TestClient(create_app(gateway=gateway, paper_session=session, start_paper_loop=False))
    page = client.get("/history", auth=("admin", "change-me"))
    assert page.status_code == 200
    assert "2026-12-21" in page.text
    day = client.get("/history/2026-12-21", auth=("admin", "change-me"))
    assert day.status_code == 200
    assert "ORB on ATM CE." in day.text
    download = client.get("/ledger/paper_history.json", auth=("admin", "change-me"))
    assert download.status_code == 200
    assert download.json()["days"]["2026-12-21"]["trades"][0]["trade_id"] == "t3"
