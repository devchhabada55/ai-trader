"""Afternoon chart plan: deterministic 5/10/15 TA, optional LLM overlay."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from trader.agents.llm import LLMClient
from trader.strategy.mtf import analyse_chart, compact_bars, resample
from trader.strategy.setups import Bar

ALLOWED_PREFER = {"CE", "PE", "none"}
ALLOWED_BIAS = {"bullish", "bearish", "range"}


class ChartAnalyst:
    def __init__(self, llm: LLMClient | None = None) -> None:
        self.llm = llm or LLMClient()

    def plan(
        self,
        nifty_bars: list[Bar],
        bank_bars: list[Bar],
        nifty_vwap_bars: list[Bar] | None = None,
        bank_vwap_bars: list[Bar] | None = None,
        nifty_vwap_available: bool = True,
        bank_vwap_available: bool = True,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        nifty = analyse_chart(nifty_bars, nifty_vwap_bars, nifty_vwap_available, now=now)
        bank = (
            analyse_chart(bank_bars, bank_vwap_bars, bank_vwap_available, now=now)
            if bank_bars
            else dict(nifty)
        )
        plan = {
            "nifty": nifty,
            "banknifty": bank,
            "source": "deterministic_mtf",
            "notes": "Afternoon plan from 5/10/15-minute structure, futures VWAP, SMA, and RSI.",
            "vwap_source": "near_month_futures",
        }
        overlay = self._llm_overlay(nifty_bars, bank_bars, plan, now=now)
        if overlay:
            plan["nifty"] = _merge_view(nifty, overlay.get("nifty") or {})
            plan["banknifty"] = _merge_view(bank, overlay.get("banknifty") or {})
            plan["source"] = "llm_mtf"
            plan["notes"] = str(overlay.get("notes") or plan["notes"])
        return plan

    def _llm_overlay(
        self,
        nifty_bars: list[Bar],
        bank_bars: list[Bar],
        deterministic: dict[str, Any],
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        if not self.llm.available():
            return None
        payload = {
            "nifty_5m": compact_bars(resample(nifty_bars, 5, now=now) if now else nifty_bars),
            "nifty_10m": compact_bars(resample(nifty_bars, 10, now=now), 16),
            "nifty_15m": compact_bars(resample(nifty_bars, 15, now=now), 12),
            "banknifty_5m": compact_bars(resample(bank_bars, 5, now=now) if now else bank_bars),
            "banknifty_10m": compact_bars(resample(bank_bars, 10, now=now), 16),
            "banknifty_15m": compact_bars(resample(bank_bars, 15, now=now), 12),
            "deterministic": {
                "nifty": _public_view(deterministic["nifty"]),
                "banknifty": _public_view(deterministic["banknifty"]),
            },
        }
        parsed = self.llm.complete_json(
            "You are doing intraday index-option technical analysis after 11:30 IST. "
            "Use only the supplied 5/10/15-minute candles. Do not invent prices. "
            "Decide the rest-of-day bias for buying CE or PE. "
            "Schema: "
            '{"nifty":{"bias":"bullish|bearish|range","prefer":"CE|PE|none","confidence":0.0,"reasons":[]},'
            '"banknifty":{"bias":"bullish|bearish|range","prefer":"CE|PE|none","confidence":0.0,"reasons":[]},'
            '"notes":""}\n'
            f"DATA: {json.dumps(payload, default=str)[:12000]}",
            strong=True,
        )
        if not parsed:
            return None
        return parsed


def _public_view(view: dict[str, Any]) -> dict[str, Any]:
    return {
        "bias": view.get("bias"),
        "prefer": view.get("prefer"),
        "confidence": view.get("confidence"),
        "timeframes": view.get("timeframes"),
    }


def _merge_view(base: dict[str, Any], llm_view: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    bias = str(llm_view.get("bias") or "")
    prefer = str(llm_view.get("prefer") or "")
    confidence = float(llm_view.get("confidence") or 0)
    if bias not in ALLOWED_BIAS or prefer not in ALLOWED_PREFER or confidence < 0.55:
        return merged
    # Keep the LLM call only when it does not fight a clear multi-timeframe tape.
    if base.get("prefer") in {"CE", "PE"} and prefer not in {base.get("prefer"), "none"}:
        merged["llm_rejected"] = "LLM side conflicted with 5/10/15 confluence"
        return merged
    merged["bias"] = bias
    merged["prefer"] = prefer
    merged["confidence"] = confidence
    merged["llm_reasons"] = llm_view.get("reasons") or []
    merged["source"] = "llm_mtf"
    return merged


def side_allowed(plan: dict[str, Any] | None, instrument: str) -> bool:
    if not plan:
        return True
    view = plan.get("banknifty") if "BANKNIFTY" in instrument else plan.get("nifty")
    prefer = str((view or {}).get("prefer") or "none")
    if prefer == "none":
        return False
    if instrument.endswith("CE"):
        return prefer == "CE"
    if instrument.endswith("PE"):
        return prefer == "PE"
    return False
