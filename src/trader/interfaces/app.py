"""FastAPI dashboard: login, Kite session, quotes, research, kill switch."""

from __future__ import annotations

import os
import secrets
from pathlib import Path

from fastapi import Depends, FastAPI, Form, HTTPException, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from trader.agents.pipeline import ResearchPipeline
from trader.config import get_settings
from trader.db import init_db
from trader.execution.kite_client import KiteGateway
from trader.execution.session_store import SessionStore
from trader.logging_setup import setup_logging
from trader.ops.keepalive import start_keepalive
from trader.ops.kill_switch import KillSwitch
from trader.ops.pipeline import TradingPipeline
from trader.ops.scheduler import refresh_news
from trader.paper.account import initialize_paper_account
from trader.paper.session import PaperSession
from trader.paper.status import describe_status

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
security = HTTPBasic(auto_error=False)
PHONE_SITE_ORIGIN = "https://trader-phone.onrender.com"


def render_page(request: Request, name: str, context: dict, status_code: int = 200):
    payload = {key: value for key, value in context.items() if key != "request"}
    return TEMPLATES.TemplateResponse(request, name, payload, status_code=status_code)


def cors_origins(static_site_origin: str) -> list[str]:
    origins = [item.strip() for item in (static_site_origin or "").split(",") if item.strip()]
    if origins:
        return origins
    if os.getenv("RENDER"):
        return [PHONE_SITE_ORIGIN]
    return []


def create_app(
    gateway: KiteGateway | None = None,
    pipeline: TradingPipeline | None = None,
    paper_session: PaperSession | None = None,
    start_paper_loop: bool | None = None,
) -> FastAPI:
    setup_logging()
    try:
        init_db()
    except Exception:
        raise RuntimeError("Database initialization failed; paper loop was not started") from None
    settings = get_settings()
    if os.getenv("PAPER_ACCOUNT_INITIALIZE", "").strip().lower() in {"1", "true", "yes", "on"}:
        try:
            initialize_paper_account(settings.trading.capital)
        except RuntimeError:
            pass
    app = FastAPI(title="Intraday Zerodha Trader")
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.env.dashboard_password + "-session",
        https_only=bool(os.getenv("RENDER")),
        same_site="lax",
    )
    origins = cors_origins(settings.env.static_site_origin)
    if origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_credentials=True,
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type"],
        )
    static_dir = Path(__file__).parent / "static"
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    store = SessionStore()
    kite = gateway or KiteGateway(store=store)
    trade = pipeline or TradingPipeline()
    kill = KillSwitch()
    research = ResearchPipeline()
    paper = paper_session or PaperSession(kite=kite, paper=trade.paper)
    trade.paper_session = paper
    app.state.paper = paper
    app.state.pipeline = trade
    try:
        kill.active()
        store.status()
    except Exception:
        pass
    if start_paper_loop is None:
        start_paper_loop = os.getenv("PAPER_SESSION_ENABLED", "true").lower() not in {"0", "false", "no"}
    if start_paper_loop and settings.paper.enabled:
        paper.start_background()
    start_keepalive()

    def authed(request: Request, credentials: HTTPBasicCredentials | None = Depends(security)) -> bool:
        if request.session.get("user") == settings.env.dashboard_username:
            return True
        if credentials is not None:
            user_ok = secrets.compare_digest(credentials.username, settings.env.dashboard_username)
            pass_ok = secrets.compare_digest(credentials.password, settings.env.dashboard_password)
            if user_ok and pass_ok:
                request.session["user"] = credentials.username
                return True
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            headers={"WWW-Authenticate": "Basic"},
        )

    def ctx(request: Request, **extra):
        banner = None
        if kill.active():
            banner = "Kill switch is active. New entries are blocked."
        elif not store.status().get("logged_in"):
            banner = "Kite session missing or expired. Log in before market open."
        base = {"request": request, "banner": banner}
        base.update(extra)
        return base

    @app.get("/health")
    def health():
        # Render HTTP health checks fail the deploy if this takes more than 5 seconds.
        status_name = str(paper.status or "idle")
        copy = describe_status(status_name, paper.last_error)
        trade_date = paper._trade_date or paper.calendar.session_date().isoformat()
        return {
            "ok": True,
            "kill": kill.cached_active(),
            "session": store.cached_status(),
            "paper": {
                "status": status_name,
                "status_title": copy["status_title"],
                "trade_date": trade_date,
                "trades_today": None,
                "pnl_today": None,
            },
        }

    @app.get("/login", response_class=HTMLResponse)
    def login_form(request: Request):
        return render_page(request, "login.html", {"banner": None, "error": None})

    @app.post("/login")
    def login_submit(request: Request, username: str = Form(), password: str = Form()):
        user_ok = secrets.compare_digest(username, settings.env.dashboard_username)
        pass_ok = secrets.compare_digest(password, settings.env.dashboard_password)
        if not (user_ok and pass_ok):
            return render_page(
                request,
                "login.html",
                {"banner": None, "error": "Invalid credentials"},
                status_code=401,
            )
        request.session["user"] = username
        return RedirectResponse("/paper", status_code=303)

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request, _: bool = Depends(authed)):
        return render_page(
            request,
            "home.html",
            ctx(
                request,
                session=store.status(),
                kite_configured=kite.configured() or kite._kite is not None,
                autonomy=settings.trading.autonomy_level,
                live_orders=settings.trading.live_orders_enabled,
                paper_clean=settings.trading.paper_loop_clean,
                kill=kill.active(),
                paper=paper.snapshot(),
            ),
        )

    @app.get("/kite/login")
    def kite_login(_: bool = Depends(authed)):
        if not kite.configured() and kite._kite is None:
            raise HTTPException(400, "Kite API keys are not configured")
        return RedirectResponse(kite.login_url())

    @app.get("/kite/callback")
    def kite_callback(request_token: str | None = None):
        # Zerodha redirect cannot send dashboard Basic auth; request_token is single-use.
        if not request_token:
            raise HTTPException(400, "missing request_token")
        kite.complete_login(request_token)
        return RedirectResponse("/paper", status_code=303)

    @app.get("/quote", response_class=HTMLResponse)
    def quote(request: Request, instrument: str = "NSE:INFY", _: bool = Depends(authed)):
        try:
            data = kite.quote([instrument]).get(instrument) or {}
            return render_page(
                request,
                "quote.html",
                {
                    "instrument": instrument,
                    "last_price": data.get("last_price"),
                    "ohlc": data.get("ohlc") or {},
                },
            )
        except Exception as exc:
            return render_page(request, "quote.html", {"error": str(exc)})

    @app.get("/portfolio", response_class=HTMLResponse)
    def portfolio(request: Request, _: bool = Depends(authed)):
        holdings = []
        positions = []
        error = None
        try:
            holdings = kite.holdings()
            raw = kite.positions()
            positions = list(raw.get("net") or [])
        except Exception as exc:
            error = str(exc)
        return render_page(
            request,
            "portfolio.html",
            ctx(request, holdings=holdings, positions=positions, error=error),
        )

    @app.get("/research", response_class=HTMLResponse)
    def research_page(request: Request, _: bool = Depends(authed)):
        snap = paper.snapshot()
        report = research.latest_report()
        return render_page(
            request,
            "research.html",
            ctx(request, report=report, snap=snap),
        )

    @app.post("/research/run")
    def research_run(_: bool = Depends(authed)):
        refresh_news()
        research.run(trade_date=__import__("trader").clock.now_ist().date().isoformat())
        return RedirectResponse("/research", status_code=303)

    @app.get("/paper", response_class=HTMLResponse)
    def paper_page(request: Request, _: bool = Depends(authed)):
        return render_page(
            request,
            "paper.html",
            ctx(
                request,
                snap=paper.snapshot(),
                session=store.status(),
                kite_configured=kite.configured() or kite._kite is not None,
            ),
        )

    @app.get("/api/paper")
    def api_paper(_: bool = Depends(authed)):
        snap = paper.snapshot()
        snap["kite"] = store.status()
        snap["live_orders"] = settings.trading.live_orders_enabled
        return snap

    @app.get("/history", response_class=HTMLResponse)
    def history_page(request: Request, _: bool = Depends(authed)):
        history = paper.journal.history()
        days = list(reversed(list((history.get("days") or {}).values())))
        return render_page(
            request,
            "history.html",
            ctx(request, history=history, days=days),
        )

    @app.get("/history/{trade_date}", response_class=HTMLResponse)
    def history_day_page(trade_date: str, request: Request, _: bool = Depends(authed)):
        history = paper.journal.history()
        day = (history.get("days") or {}).get(trade_date) or {
            "trade_date": trade_date,
            "pnl": 0,
            "trades_count": 0,
            "wins": 0,
            "losses": 0,
            "open_count": 0,
            "analysis": {},
            "trades": [],
        }
        return render_page(request, "history_day.html", ctx(request, day=day))

    @app.get("/api/history")
    def api_history(_: bool = Depends(authed)):
        return paper.journal.history()

    @app.get("/ledger/{name}")
    def ledger_download(name: str, _: bool = Depends(authed)):
        if name not in {"paper_history.json", "paper_history.csv"}:
            raise HTTPException(404, "unknown ledger file")
        path = paper.journal.ledger.root / name
        if not path.exists():
            paper.journal.ledger.save_history(paper.journal.all_trades())
        if not path.exists():
            raise HTTPException(404, "ledger file is not ready")
        media = "application/json" if name.endswith(".json") else "text/csv"
        return FileResponse(path, media_type=media, filename=name)

    @app.get("/risk", response_class=HTMLResponse)
    def risk_page(request: Request, _: bool = Depends(authed)):
        return render_page(
            request,
            "risk.html",
            ctx(
                request,
                capital=settings.trading.capital,
                cash_risk=settings.risk.cash_risk_pct,
                max_pos=settings.paper.max_open_positions,
                opt_pct=settings.risk.option_max_premium_pct,
                opt_stop=settings.paper.option_stop_pct,
                opt_target=settings.paper.option_target_pct,
                daily=settings.risk.daily_loss_pct,
                weekly=settings.risk.weekly_loss_pct,
                weekly_enabled=settings.risk.weekly_halt_enabled,
                paper_positions=trade.paper.positions(),
                pnl=round(trade.paper.realized_pnl, 2),
                pending=list(trade.pending.keys()),
                risk_status=paper.snapshot().get("risk_status"),
                missing_marks=paper.snapshot().get("missing_marks") or [],
            ),
        )

    @app.post("/kill")
    def engage_kill(_: bool = Depends(authed)):
        kill.engage("dashboard")
        paper.emergency_flatten("dashboard kill")
        return RedirectResponse("/", status_code=303)

    @app.post("/kill/release")
    def release_kill(_: bool = Depends(authed)):
        kill.release()
        from trader.db import kv_set

        kv_set("safe_mode", False)
        return RedirectResponse("/", status_code=303)

    @app.post("/approve/{proposal_id}")
    def approve(proposal_id: str, _: bool = Depends(authed)):
        trade.approve(proposal_id)
        return RedirectResponse("/risk", status_code=303)

    @app.post("/reject/{proposal_id}")
    def reject(proposal_id: str, _: bool = Depends(authed)):
        trade.reject(proposal_id)
        return RedirectResponse("/risk", status_code=303)

    @app.get("/api/holdings")
    def api_holdings(_: bool = Depends(authed)):
        return kite.holdings()

    @app.get("/api/positions")
    def api_positions(_: bool = Depends(authed)):
        return kite.positions()

    @app.get("/api/quote")
    def api_quote(instrument: str = "NSE:INFY", _: bool = Depends(authed)):
        return kite.quote([instrument])

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        if exc.status_code == 401 and "text/html" in request.headers.get("accept", ""):
            return RedirectResponse("/login", status_code=303)
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)

    return app
