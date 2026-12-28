"""Load YAML defaults and environment overrides. Secrets stay out of logs."""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

def _project_root() -> Path:
    here = Path(__file__).resolve()
    candidates = [Path.cwd(), *Path.cwd().parents]
    if len(here.parents) > 2:
        candidates.append(here.parents[2])
    for candidate in candidates:
        if (candidate / "config" / "default.yaml").exists():
            return candidate
    return Path.cwd()


ROOT = _project_root()
CONFIG_PATH = ROOT / "config" / "default.yaml"
DEFAULT_SYMBOLS = [
    "NSE:NIFTY 50",
    "NSE:NIFTY BANK",
]


def _writable_dir(path: Path) -> Path | None:
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / ".write_test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return path
    except OSError:
        return None


def data_dir() -> Path:
    candidates: list[Path] = []
    override = os.getenv("TRADER_DATA_DIR")
    if override:
        candidates.append(Path(override))
    elif os.getenv("TRADER_DB_PATH"):
        candidates.append(Path(os.getenv("TRADER_DB_PATH", "")).parent)
    candidates.append(ROOT / "data")
    for path in candidates:
        ready = _writable_dir(path)
        if ready is not None:
            return ready
    raise RuntimeError("No writable data directory is available")


def db_path() -> Path:
    override = os.getenv("TRADER_DB_PATH")
    path = Path(override) if override else data_dir() / "trader.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


ALLOWED_DATABASE_BACKENDS = {"sqlite", "postgres"}
TLS_DATABASE_SSL_MODES = {"require", "verify-ca", "verify-full"}


def database_backend() -> str:
    value = (os.getenv("DATABASE_BACKEND") or "sqlite").strip().lower()
    if value not in ALLOWED_DATABASE_BACKENDS:
        raise ValueError("DATABASE_BACKEND must be sqlite or postgres")
    return value


def database_url() -> str:
    url = (os.getenv("DATABASE_URL") or "").strip()
    if not url:
        raise RuntimeError("DATABASE_URL is required when DATABASE_BACKEND=postgres")
    return url


def database_ssl_mode() -> str:
    mode = (os.getenv("DATABASE_SSL_MODE") or "require").strip().lower()
    if mode not in TLS_DATABASE_SSL_MODES:
        raise RuntimeError(
            "DATABASE_SSL_MODE must enforce TLS (require, verify-ca, or verify-full)"
        )
    return mode


def database_schema() -> str | None:
    value = (os.getenv("DATABASE_SCHEMA") or "").strip()
    if not value:
        return None
    if not value.replace("_", "").isalnum() or value[0].isdigit():
        raise RuntimeError("DATABASE_SCHEMA must be a simple SQL identifier")
    return value


def raw_dir() -> Path:
    path = data_dir() / "raw"
    path.mkdir(parents=True, exist_ok=True)
    return path


def session_key_path() -> Path:
    return data_dir() / ".session_key"


# Backwards-compatible defaults for local runs. Prefer the functions above.
DATA_DIR = ROOT / "data"
DB_PATH = DATA_DIR / "trader.db"
RAW_DIR = DATA_DIR / "raw"
SESSION_KEY_PATH = DATA_DIR / ".session_key"


def _load_yaml() -> dict[str, Any]:
    if not CONFIG_PATH.exists():
        return {}
    with CONFIG_PATH.open(encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


class TradingConfig(BaseModel):
    capital: float = 100_000
    autonomy_level: str = "L1"
    live_orders_enabled: bool = False
    paper_loop_clean: bool = False
    timezone: str = "Asia/Kolkata"


class SessionConfig(BaseModel):
    preopen: str = "09:00"
    market_open: str = "09:15"
    first_entry: str = "09:30"
    afternoon_analysis: str = "11:30"
    last_entry: str = "14:45"
    flatten_cash: str = "15:10"
    flatten_options: str = "15:15"
    market_close: str = "15:30"
    options_close: str = "15:45"
    token_expiry: str = "06:00"


class RiskConfig(BaseModel):
    cash_risk_pct: float = 0.5
    cash_max_notional_pct: float = 20.0
    cash_max_positions: int = 3
    cash_notional_leverage: float = 1.0
    option_max_lots: int = 1
    option_max_premium_pct: float = 12.0
    option_max_positions: int = 3
    combined_open_risk_pct: float = 1.5
    daily_loss_pct: float = 3.0
    weekly_loss_pct: float = 4.0
    weekly_halt_enabled: bool = False
    peak_drawdown_pct: float = 8.0
    max_order_volume_pct: float = 1.0
    nifty_lot_size: int = 65
    banknifty_lot_size: int = 30
    mixed_regime_size_factor: float = 0.5
    high_event_size_factor: float = 0.5


class CostConfig(BaseModel):
    equity_brokerage_pct: float = 0.03
    equity_brokerage_cap: float = 20.0
    equity_stt_sell_pct: float = 0.025
    equity_exchange_pct: float = 0.00307
    equity_sebi_per_crore: float = 10.0
    equity_stamp_buy_pct: float = 0.003
    gst_pct: float = 18.0
    option_brokerage: float = 20.0
    option_stt_sell_pct: float = 0.15
    option_exchange_pct: float = 0.03553
    option_stamp_buy_pct: float = 0.003
    slippage_bps: float = 5.0


class KiteLimits(BaseModel):
    quote_rps: int = 1
    historical_rps: int = 3
    order_rps: int = 10
    order_rpm: int = 400
    order_rpd: int = 5000
    market_protection: int = -1


class UniverseConfig(BaseModel):
    min_avg_daily_value: float = 50_000_000
    watchlist_limit: int = 40
    default_symbols: list[str] = Field(default_factory=lambda: list(DEFAULT_SYMBOLS))


class SetupConfig(BaseModel):
    opening_range_breakout: bool = True
    vwap_pullback: bool = True
    failed_breakout: bool = True
    momentum_chase: bool = True
    residual_momentum: bool = True
    residual_reversion: bool = True
    opening_range_minutes: int = 15
    volume_confirm_mult: float = 1.2
    residual_min_bars: int = 6
    residual_min_names: int = 4
    residual_momentum_min: float = 0.004
    residual_reversion_z: float = 1.5


class LLMConfig(BaseModel):
    timeout_seconds: int = 30
    daily_budget_inr: float = 200


class OpsConfig(BaseModel):
    heartbeat_seconds: int = 15
    reconcile_seconds: int = 5
    proposal_ttl_seconds: int = 60


class PaperConfig(BaseModel):
    enabled: bool = True
    start_date: str = "2026-12-21"
    max_trades_per_day: int = 5
    max_open_positions: int = 3
    option_stop_pct: float = 5.0
    option_target_pct: float = 10.0
    first_trade_min_rr: float = 1.5
    later_trade_min_rr: float = 1.2
    first_trade_min_confidence: float = 0.52
    later_trade_min_confidence: float = 0.50
    poll_seconds: int = 30
    nifty_expiry_rule: str = "nearest"
    banknifty_expiry_rule: str = "monthly"
    option_max_spread_pct: float = 1.5
    quote_max_age_seconds: int = 120
    regime_refresh_minutes: int = 15
    stop_loss_cooldown_minutes: int = 15


class AppSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=str(ROOT / ".env"), extra="ignore")

    kite_api_key: str = ""
    kite_api_secret: str = ""
    kite_redirect_url: str = "http://127.0.0.1:8000/kite/callback"
    dashboard_host: str = "127.0.0.1"
    dashboard_port: int = 8000
    static_site_origin: str = ""
    public_base_url: str = ""
    dashboard_username: str = "admin"
    dashboard_password: str = "change-me"
    session_encryption_key: str = ""
    trading_capital: float | None = None
    autonomy_level: str | None = None
    live_orders_enabled: bool | None = None
    paper_loop_clean: bool | None = None
    llm_provider: str = "openai_compatible"
    llm_api_key: str = ""
    llm_base_url: str = "https://api.openai.com/v1"
    llm_model: str = "gpt-4.1-mini"
    llm_strong_model: str = "gpt-4.1"
    llm_daily_budget_inr: float | None = None
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    news_rss_urls: str = ""


class Settings(BaseModel):
    trading: TradingConfig
    session: SessionConfig
    risk: RiskConfig
    costs: CostConfig
    kite: KiteLimits
    universe: UniverseConfig
    setups: SetupConfig
    llm: LLMConfig
    ops: OpsConfig
    paper: PaperConfig
    env: AppSettings

    @property
    def db_path(self) -> Path:
        return db_path()


def _as_bool(value: str | None) -> bool | None:
    if value is None or value == "":
        return None
    return value.strip().lower() in {"1", "true", "yes", "on"}


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    load_dotenv(ROOT / ".env")
    raw = _load_yaml()
    env = AppSettings()
    trading = TradingConfig(**(raw.get("trading") or {}))
    if env.trading_capital is not None:
        trading.capital = env.trading_capital
    if env.autonomy_level:
        trading.autonomy_level = env.autonomy_level
    live = _as_bool(os.getenv("LIVE_ORDERS_ENABLED"))
    if live is not None:
        trading.live_orders_enabled = live
    paper = _as_bool(os.getenv("PAPER_LOOP_CLEAN"))
    if paper is not None:
        trading.paper_loop_clean = paper
    llm = LLMConfig(**(raw.get("llm") or {}))
    if env.llm_daily_budget_inr is not None:
        llm.daily_budget_inr = env.llm_daily_budget_inr
    data_dir()
    raw_dir()
    return Settings(
        trading=trading,
        session=SessionConfig(**(raw.get("session") or {})),
        risk=RiskConfig(**(raw.get("risk") or {})),
        costs=CostConfig(**(raw.get("costs") or {})),
        kite=KiteLimits(**(raw.get("kite") or {})),
        universe=UniverseConfig(**(raw.get("universe") or {})),
        setups=SetupConfig(**(raw.get("setups") or {})),
        llm=llm,
        ops=OpsConfig(**(raw.get("ops") or {})),
        paper=PaperConfig(**(raw.get("paper") or {})),
        env=env,
    )


def reload_settings() -> Settings:
    get_settings.cache_clear()
    return get_settings()
