from fastapi.testclient import TestClient

from trader.execution.kite_client import KiteGateway
from trader.execution.session_store import SessionStore
from trader.interfaces.app import create_app
from tests.fakes import FakeKite


def _client(tmp_db, monkeypatch):
    monkeypatch.setenv("DASHBOARD_USERNAME", "admin")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "change-me")
    from trader.config import reload_settings

    reload_settings()
    store = SessionStore(tmp_db)
    gateway = KiteGateway(kite=FakeKite(), store=store)
    app = create_app(gateway=gateway)
    return TestClient(app), store


def test_health_open(tmp_db, monkeypatch):
    client, _ = _client(tmp_db, monkeypatch)
    res = client.get("/health")
    assert res.status_code == 200
    assert res.json()["ok"] is True


def test_health_does_not_build_paper_snapshot(tmp_db, monkeypatch):
    client, _ = _client(tmp_db, monkeypatch)

    def boom(*_args, **_kwargs):
        raise AssertionError("health must not build a paper snapshot")

    monkeypatch.setattr("trader.paper.session.PaperSession.snapshot", boom)
    res = client.get("/health")
    assert res.status_code == 200
    assert res.json()["ok"] is True


def test_login_page_renders(tmp_db, monkeypatch):
    client, _ = _client(tmp_db, monkeypatch)
    res = client.get("/login")
    assert res.status_code == 200
    assert "Sign in" in res.text


def test_phone_origin_can_read_paper_api(tmp_db, monkeypatch):
    monkeypatch.setenv("STATIC_SITE_ORIGIN", "https://trader-phone.onrender.com")
    from trader.config import reload_settings

    reload_settings()
    client, _ = _client(tmp_db, monkeypatch)
    preflight = client.options(
        "/api/paper",
        headers={
            "Origin": "https://trader-phone.onrender.com",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "Authorization",
        },
    )
    assert preflight.status_code in {200, 204}
    assert preflight.headers.get("access-control-allow-origin") == "https://trader-phone.onrender.com"
    res = client.get(
        "/api/paper",
        auth=("admin", "change-me"),
        headers={"Origin": "https://trader-phone.onrender.com"},
    )
    assert res.status_code == 200
    assert res.headers.get("access-control-allow-origin") == "https://trader-phone.onrender.com"


def test_home_requires_auth(tmp_db, monkeypatch):
    client, _ = _client(tmp_db, monkeypatch)
    assert client.get("/").status_code == 401
    res = client.get("/", auth=("admin", "change-me"))
    assert res.status_code == 200
    assert "Kite session" in res.text


def test_login_callback_and_quote(tmp_db, monkeypatch):
    client, store = _client(tmp_db, monkeypatch)
    res = client.get("/kite/callback?request_token=good-token", follow_redirects=False)
    assert res.status_code == 303
    assert store.load()["access_token"] == "access-xyz"
    quote = client.get("/api/quote?instrument=NSE:INFY", auth=("admin", "change-me"))
    assert quote.status_code == 200
    assert quote.json()["NSE:INFY"]["last_price"] == 1512.5
    holdings = client.get("/api/holdings", auth=("admin", "change-me"))
    assert holdings.json()[0]["tradingsymbol"] == "INFY"
    positions = client.get("/api/positions", auth=("admin", "change-me"))
    assert "net" in positions.json()


def test_kill_switch(tmp_db, monkeypatch):
    client, _ = _client(tmp_db, monkeypatch)
    res = client.post("/kill", auth=("admin", "change-me"), follow_redirects=True)
    assert res.status_code == 200
    health = client.get("/health").json()
    assert health["kill"] is True
    released = client.post("/kill/release", auth=("admin", "change-me"), follow_redirects=True)
    assert released.status_code == 200
    assert client.get("/health").json()["kill"] is False


def test_paper_page(tmp_db, monkeypatch):
    client, _ = _client(tmp_db, monkeypatch)
    res = client.get("/paper", auth=("admin", "change-me"))
    assert res.status_code == 200
    assert "Paper" in res.text
    assert "max" in res.text
    api = client.get("/api/paper", auth=("admin", "change-me"))
    assert api.status_code == 200
    assert "status_title" in api.json()
    assert "next_action" in api.json()
