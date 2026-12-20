"""Zerodha cash MIS and option cost model."""

from __future__ import annotations

from trader.config import CostConfig, get_settings


def _brokerage_equity(turnover: float, cfg: CostConfig) -> float:
    return min(turnover * cfg.equity_brokerage_pct / 100.0, cfg.equity_brokerage_cap)


def equity_round_trip_cost(
    buy_value: float, sell_value: float, cfg: CostConfig | None = None
) -> dict[str, float]:
    cfg = cfg or get_settings().costs
    brokerage = _brokerage_equity(buy_value, cfg) + _brokerage_equity(sell_value, cfg)
    stt = sell_value * cfg.equity_stt_sell_pct / 100.0
    exchange = (buy_value + sell_value) * cfg.equity_exchange_pct / 100.0
    sebi = (buy_value + sell_value) * cfg.equity_sebi_per_crore / 10_000_000
    stamp = buy_value * cfg.equity_stamp_buy_pct / 100.0
    gst = (brokerage + exchange + sebi) * cfg.gst_pct / 100.0
    slip = (buy_value + sell_value) * cfg.slippage_bps / 10_000.0
    total = brokerage + stt + exchange + sebi + stamp + gst + slip
    return {
        "brokerage": brokerage,
        "stt": stt,
        "exchange": exchange,
        "sebi": sebi,
        "stamp": stamp,
        "gst": gst,
        "slippage": slip,
        "total": total,
    }


def option_round_trip_cost(
    buy_premium: float, sell_premium: float, cfg: CostConfig | None = None
) -> dict[str, float]:
    cfg = cfg or get_settings().costs
    brokerage = cfg.option_brokerage * 2
    stt = sell_premium * cfg.option_stt_sell_pct / 100.0
    exchange = (buy_premium + sell_premium) * cfg.option_exchange_pct / 100.0
    sebi = (buy_premium + sell_premium) * cfg.equity_sebi_per_crore / 10_000_000
    stamp = buy_premium * cfg.option_stamp_buy_pct / 100.0
    gst = (brokerage + exchange + sebi) * cfg.gst_pct / 100.0
    slip = (buy_premium + sell_premium) * cfg.slippage_bps / 10_000.0
    total = brokerage + stt + exchange + sebi + stamp + gst + slip
    return {
        "brokerage": brokerage,
        "stt": stt,
        "exchange": exchange,
        "sebi": sebi,
        "stamp": stamp,
        "gst": gst,
        "slippage": slip,
        "total": total,
    }


def apply_slippage(price: float, side: str, cfg: CostConfig | None = None) -> float:
    cfg = cfg or get_settings().costs
    bump = price * cfg.slippage_bps / 10_000.0
    if side == "BUY":
        return price + bump
    return max(price - bump, 0.01)
