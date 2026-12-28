"""Research agents. Deterministic fallbacks run when the LLM is unavailable."""

from __future__ import annotations

from datetime import datetime
from uuid import uuid4

from trader.agents.llm import LLMClient
from trader.clock import now_ist
from trader.config import get_settings
from trader.schemas.cards import EventCard, TechnicalView, Watchlist, WatchlistItem
from trader.strategy.regime import classify_regime
from trader.strategy.setups import Bar, opening_range_bars, vwap


class UniverseScreener:
    def screen(self, trade_date: str, symbols: list[str] | None = None) -> Watchlist:
        settings = get_settings()
        symbols = symbols or settings.universe.default_symbols
        items = [
            WatchlistItem(instrument=s, reason="default liquid universe", excluded=False)
            for s in symbols[: settings.universe.watchlist_limit]
        ]
        return Watchlist(trade_date=trade_date, items=items, sources=["config:universe.default_symbols"])


class TechnicalAnalyst:
    def view(self, instrument: str, bars: list[Bar]) -> TechnicalView:
        last = bars[-1].close if bars else 0.0
        level = vwap(bars) if bars else None
        if len(bars) >= 3 and bars[-1].close > bars[0].close:
            trend = "up"
        elif len(bars) >= 3 and bars[-1].close < bars[0].close:
            trend = "down"
        else:
            trend = "range"
        or_bars, _missing = opening_range_bars(
            bars,
            minutes=get_settings().setups.opening_range_minutes,
        )
        or_high = max((b.high for b in or_bars), default=None) if or_bars else None
        or_low = min((b.low for b in or_bars), default=None) if or_bars else None
        vol_ratio = None
        if len(bars) >= 2:
            avg = sum(b.volume for b in bars[:-1]) / (len(bars) - 1)
            vol_ratio = (bars[-1].volume / avg) if avg else None
        return TechnicalView(
            instrument=instrument,
            trend=trend,  # type: ignore[arg-type]
            vwap=level,
            opening_range_high=or_high,
            opening_range_low=or_low,
            last_price=last,
            volume_ratio=vol_ratio,
            notes=f"Trend {trend} from {len(bars)} bars.",
            sources=[f"candles:{instrument}"],
        )


class NewsEventAnalyst:
    def __init__(self, llm: LLMClient | None = None) -> None:
        self.llm = llm or LLMClient()

    def cards(self, news_items: list[dict]) -> list[EventCard]:
        cards: list[EventCard] = []
        for item in news_items[:20]:
            title = item.get("title") or ""
            body = item.get("body") or ""
            parsed = None
            if self.llm.available():
                parsed = self.llm.complete_json(
                    "Classify this news item. Schema: "
                    '{"materiality":"noise|low|material","direction":"bullish|bearish|unclear",'
                    '"instruments":[],"confidence":0.0,"priced_in":false}\n'
                    f"DATA TITLE: {title}\nDATA BODY: {body[:1500]}"
                )
            materiality = "low"
            direction = "unclear"
            instruments: list[str] = []
            confidence = 0.4
            priced_in = False
            if parsed:
                materiality = parsed.get("materiality") or materiality
                direction = parsed.get("direction") or direction
                instruments = parsed.get("instruments") or []
                confidence = float(parsed.get("confidence") or confidence)
                priced_in = bool(parsed.get("priced_in"))
            else:
                lowered = f"{title} {body}".lower()
                if any(w in lowered for w in ["fraud", "raid", "default", "downgrade"]):
                    materiality, direction, confidence = "material", "bearish", 0.55
                elif any(w in lowered for w in ["order win", "upgrade", "beats", "record profit"]):
                    materiality, direction, confidence = "material", "bullish", 0.55
            cards.append(
                EventCard(
                    card_id=str(uuid4()),
                    headline=title,
                    instruments=instruments,
                    materiality=materiality,  # type: ignore[arg-type]
                    direction=direction,  # type: ignore[arg-type]
                    priced_in=priced_in,
                    confidence=confidence,
                    sources=[item.get("id") or item.get("url") or "news"],
                    window="session",
                    created_at=now_ist(),
                )
            )
        return cards


class MacroSectorAnalyst:
    def regime(self, trade_date: str, nifty_change_pct: float | None, high_event: bool = False):
        return classify_regime(trade_date, nifty_change_pct, high_event=high_event)


class DevilsAdvocate:
    def objections(self, thesis: str, evidence: list[str]) -> list[str]:
        objections = []
        if len(evidence) < 2:
            objections.append("Thesis cites fewer than two evidence sources.")
        if "already" in thesis.lower():
            objections.append("Move may already be priced in.")
        if not objections:
            objections.append("No independent contradiction found in stored evidence.")
        return objections


class Reviewer:
    def review(self, thesis: str, pnl: float, exit_reason: str) -> dict:
        thesis_right = pnl > 0
        return {
            "thesis_right": thesis_right,
            "execution_ok": exit_reason in {"target", "stop", "flatten"},
            "luck": abs(pnl) < 50,
            "notes": f"Exit {exit_reason}; pnl {pnl:.2f}. Thesis: {thesis[:180]}",
            "created_at": now_ist().isoformat(),
        }
