"""Paper session: research first, then at most 5 quality trades, exits at stop/target."""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime
from typing import Any
from uuid import uuid4

from trader.agents.pipeline import ResearchPipeline
from trader.clock import get_clock, now_ist
from trader.config import get_settings
from trader.data.calendar import TradingCalendar
from trader.data.candles import CandleLoader
from trader.data.instruments import InstrumentStore
from trader.db import audit, kv_get, kv_set
from trader.execution.broker import OrderIntent, Position
from trader.execution.kite_client import KiteGateway
from trader.execution.paper import PaperBroker
from trader.ops.kill_switch import KillSwitch
from trader.paper.journal import PaperJournal
from trader.paper.quality import evaluate_quality
from trader.paper.status import enrich_snapshot
from trader.risk.engine import OpenRisk, RiskEngine, RiskState
from trader.schemas.cards import RegimeTag
from trader.strategy.cross_section import CrossSectionEngine
from trader.strategy.options import candidate_rows, option_instrument, pick_affordable
from trader.strategy.regime import classify_regime
from trader.strategy.setups import Bar, SetupEngine

log = logging.getLogger(__name__)


def _bars_from_rows(rows: list[dict]) -> list[Bar]:
    bars = []
    for row in rows:
        ts = row.get("ts") or row.get("date")
        if isinstance(ts, str):
            ts = datetime.fromisoformat(ts)
        bars.append(
            Bar(
                ts=ts,
                open=float(row["open"]),
                high=float(row["high"]),
                low=float(row["low"]),
                close=float(row["close"]),
                volume=float(row.get("volume") or 0),
            )
        )
    return bars


class PaperSession:
    def __init__(
        self,
        kite: KiteGateway | None = None,
        paper: PaperBroker | None = None,
        journal: PaperJournal | None = None,
    ) -> None:
        self.settings = get_settings()
        self.clock = get_clock()
        self.calendar = TradingCalendar()
        self.kite = kite or KiteGateway()
        self.paper = paper or PaperBroker(self.settings.trading.capital)
        self.journal = journal or PaperJournal()
        self.research = ResearchPipeline()
        self.setups = SetupEngine()
        self.cross = CrossSectionEngine()
        self.risk = RiskEngine()
        self.kill = KillSwitch()
        self.instruments = InstrumentStore()
        self.candles = CandleLoader()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.status = "idle"
        self.last_error: str | None = None
        self._restore_open_trades()

    def snapshot(self) -> dict[str, Any]:
        today = self.calendar.session_date().isoformat()
        trades = self.journal.trades_on(today)
        payload = {
            "status": self.status,
            "last_error": self.last_error,
            "trade_date": today,
            "trades_today": len(trades),
            "max_trades": self.settings.paper.max_trades_per_day,
            "slots_left": max(self.settings.paper.max_trades_per_day - len(trades), 0),
            "open_positions": [p.__dict__ for p in self.paper.positions()],
            "pnl_today": round(self.journal.realized_pnl(today), 2),
            "pnl_total": round(self.journal.realized_pnl(), 2),
            "trades": trades,
            "recent": self.journal.recent(30),
            "weekly_halt_enabled": self.settings.risk.weekly_halt_enabled,
            "research_ready": bool(kv_get(f"paper_research_{today}")),
            "updated_at": now_ist().isoformat(),
            "start_date": self.settings.paper.start_date,
        }
        return enrich_snapshot(payload)

    def start_background(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._loop, name="paper-session", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        log.info("Paper session loop started")
        while not self._stop.is_set():
            try:
                self.step()
            except Exception as exc:
                self.last_error = str(exc)
                self.status = "error"
                log.exception("Paper session step failed")
            self._stop.wait(self.settings.paper.poll_seconds)

    def step(
        self,
        now: datetime | None = None,
        bars_by_symbol: dict[str, list[Bar]] | None = None,
        prices: dict[str, float] | None = None,
        report: dict | None = None,
    ) -> dict:
        ts = now_ist(now)
        today = ts.date().isoformat()
        start_date = self.settings.paper.start_date
        if bars_by_symbol is None and start_date and today < start_date:
            self.status = "waiting_until_start_date"
            return self.snapshot()
        if not self.calendar.is_trading_day(ts.date()):
            self.status = "market_closed"
            return self.snapshot()
        if self.kill.active():
            self._flatten(prices or {}, "kill switch")
            self.status = "killed"
            return self.snapshot()

        live_data = bars_by_symbol is None
        if live_data:
            if not self.kite.store.load():
                self.status = "waiting_for_kite_login"
                return self.snapshot()
            try:
                bars_by_symbol, prices = self._load_market()
            except Exception as exc:
                self.last_error = str(exc)
                self.status = "waiting_for_market_data"
                return self.snapshot()

        prices = prices or {}
        bars_by_symbol = bars_by_symbol or {}

        if self.clock.should_flatten_options(ts):
            self._manage_exits(prices, ts, force_flatten=True)
            self.status = "flattened"
            kv_set("paper_status", self.snapshot())
            return self.snapshot()

        self._manage_exits(
            prices,
            ts,
            force_flatten=False,
            flatten_cash=self.clock.should_flatten_cash(ts),
        )
        if self.clock.should_flatten_cash(ts):
            self.status = "flattened" if not self.paper.positions() else "managing_open_trade"
            kv_set("paper_status", self.snapshot())
            return self.snapshot()

        if not self.clock.can_enter(ts):
            self.status = "waiting_for_entry_window"
            return self.snapshot()

        report = report or self._ensure_research(today, bars_by_symbol, prices)
        if not report:
            self.status = "researching"
            return self.snapshot()

        if self.journal.count_entries(today) >= self.settings.paper.max_trades_per_day:
            self.status = "daily_cap_reached"
            return self.snapshot()
        if len(self.paper.positions()) >= self.settings.paper.max_open_positions:
            self.status = "managing_open_trade"
            return self.snapshot()

        self._maybe_enter(today, report, bars_by_symbol, prices, ts)
        kv_set("paper_status", self.snapshot())
        return self.snapshot()

    def _ensure_research(
        self,
        today: str,
        bars_by_symbol: dict[str, list[Bar]],
        prices: dict[str, float],
    ) -> dict | None:
        cached = kv_get(f"paper_research_{today}")
        if cached:
            latest = self.research.latest_report()
            if latest and latest.get("trade_date") == today:
                return latest
        nifty_change = None
        nifty_bars = bars_by_symbol.get("NSE:NIFTY 50") or []
        if nifty_bars:
            first = nifty_bars[0].open
            last = nifty_bars[-1].close
            if first:
                nifty_change = (last - first) / first * 100.0
        report = self.research.run(today, bars_by_symbol=bars_by_symbol, nifty_change_pct=nifty_change)
        kv_set(f"paper_research_{today}", {"report_id": report["report_id"], "at": now_ist().isoformat()})
        self.status = "research_ready"
        return report

    def _maybe_enter(
        self,
        today: str,
        report: dict,
        bars_by_symbol: dict[str, list[Bar]],
        prices: dict[str, float],
        now: datetime,
    ) -> None:
        regime_payload = report.get("regime") or {}
        regime = RegimeTag(**regime_payload) if regime_payload else classify_regime(today, 0.0)
        first_trade = self.journal.count_entries(today) == 0
        candidates = []
        held = {p.instrument for p in self.paper.positions()}
        for instrument, bars in bars_by_symbol.items():
            if instrument in held or instrument.endswith("NIFTY 50"):
                continue
            if len(bars) < 4:
                continue
            book = "index_option" if instrument.startswith("NFO:") else "cash_mis"
            for proposal in self.setups.evaluate(instrument, bars, regime, now=now, book=book):
                ok, reasons, packet = evaluate_quality(proposal, report, bars, first_trade)
                if not ok:
                    audit("paper_skip", {"instrument": instrument, "reasons": reasons, "setup": proposal.setup})
                    continue
                candidates.append((proposal, packet, bars))
        held = {p.instrument for p in self.paper.positions()}
        for proposal in self.cross.evaluate(bars_by_symbol, regime, now=now):
            if proposal.instrument in held:
                continue
            bars = bars_by_symbol.get(proposal.instrument) or []
            ok, reasons, packet = evaluate_quality(proposal, report, bars, first_trade)
            if not ok:
                audit("paper_skip", {"instrument": proposal.instrument, "reasons": reasons, "setup": proposal.setup})
                continue
            candidates.append((proposal, packet, bars))
        if not candidates:
            self.status = "no_quality_setup"
            return
        candidates.sort(key=lambda item: (item[0].confidence, item[1]["reward_risk"]), reverse=True)
        proposal, packet, _bars = candidates[0]
        state = self._risk_state(today)
        option_lot = None
        if proposal.book == "index_option":
            option_lot = self.instruments.lot_size_for(proposal.instrument) or self.settings.risk.nifty_lot_size
        decision = self.risk.evaluate(
            proposal,
            state,
            regime=regime,
            last_price=prices.get(proposal.instrument, proposal.entry_price),
            option_lot=option_lot,
            now=now,
        )
        if decision.action == "reject" or decision.quantity <= 0:
            audit("paper_risk_reject", decision.model_dump())
            self.status = "risk_rejected"
            return
        intent = OrderIntent(
            proposal_id=proposal.proposal_id,
            instrument=proposal.instrument,
            side=proposal.side,
            quantity=decision.quantity,
            price=proposal.entry_price,
            product="MIS",
            idempotency_key=proposal.proposal_id,
        )
        self.paper.place(intent, last_price=prices.get(proposal.instrument, proposal.entry_price))
        fill_px = self.paper.positions()[-1].average_price if self.paper.positions() else proposal.entry_price
        for pos in self.paper.positions():
            if pos.instrument == proposal.instrument:
                pos.stop_loss = proposal.stop_loss
                pos.target = proposal.target
                fill_px = pos.average_price
        trade_id = str(uuid4())
        self.journal.open_trade(
            {
                "trade_id": trade_id,
                "trade_date": today,
                "instrument": proposal.instrument,
                "side": proposal.side,
                "setup": proposal.setup,
                "quantity": decision.quantity,
                "entry": fill_px,
                "stop_loss": proposal.stop_loss,
                "target": proposal.target,
                "research": {
                    "thesis": proposal.thesis,
                    "invalidation": proposal.invalidation,
                    "quality": packet,
                    "risk": decision.model_dump(),
                },
            }
        )
        kv_set("paper_open_trade_id", trade_id)
        self.status = "in_trade"
        audit("paper_entry", {"trade_id": trade_id, "instrument": proposal.instrument, "qty": decision.quantity})

    def _manage_exits(
        self,
        prices: dict[str, float],
        now: datetime,
        force_flatten: bool,
        flatten_cash: bool = False,
    ) -> None:
        open_rows = {row["instrument"]: row for row in self.journal.open_trades()}
        for pos in list(self.paper.positions()):
            last = prices.get(pos.instrument, pos.average_price)
            row = open_rows.get(pos.instrument)
            stop = pos.stop_loss if pos.stop_loss is not None else (row or {}).get("stop_loss")
            target = pos.target if pos.target is not None else (row or {}).get("target")
            reason = None
            exit_px = last
            long = pos.quantity > 0
            is_option = pos.book == "index_option" or str(pos.instrument).startswith("NFO:")
            cash_flatten_due = flatten_cash or self.clock.should_flatten_cash(now)
            option_flatten_due = self.clock.should_flatten_options(now)
            if force_flatten or (is_option and option_flatten_due) or ((not is_option) and cash_flatten_due):
                reason = "flatten"
            elif stop is not None and ((long and last <= stop) or ((not long) and last >= stop)):
                reason = "stop"
                exit_px = float(stop)
            elif target is not None and ((long and last >= target) or ((not long) and last <= target)):
                reason = "target"
                exit_px = float(target)
            if not reason:
                continue
            self._close_position(pos, exit_px, reason, row)

    def _close_position(self, pos: Position, exit_px: float, reason: str, row: dict | None) -> None:
        before = self.paper.realized_pnl
        side = "SELL" if pos.quantity > 0 else "BUY"
        intent = OrderIntent(
            proposal_id=pos.proposal_id or "exit",
            instrument=pos.instrument,
            side=side,
            quantity=abs(pos.quantity),
            price=exit_px,
            product=pos.product,
            idempotency_key=f"exit-{pos.instrument}-{reason}-{now_ist().isoformat()}",
        )
        self.paper.place(intent, last_price=exit_px)
        pnl = self.paper.realized_pnl - before
        if row:
            self.journal.close_trade(row["trade_id"], exit_px, pnl, reason)
        audit("paper_exit", {"instrument": pos.instrument, "reason": reason, "pnl": pnl})
        self.status = "flat"

    def _flatten(self, prices: dict[str, float], reason: str) -> None:
        self._manage_exits(prices, now_ist(), force_flatten=True)

    def _risk_state(self, today: str) -> RiskState:
        positions = []
        for pos in self.paper.positions():
            stop = pos.stop_loss or pos.average_price
            positions.append(
                OpenRisk(
                    instrument=pos.instrument,
                    book=pos.book,
                    side="BUY" if pos.quantity > 0 else "SELL",
                    quantity=abs(pos.quantity),
                    risk_rupees=abs(pos.quantity) * abs(pos.average_price - stop),
                    notional=abs(pos.quantity) * pos.average_price,
                )
            )
        return RiskState(
            capital=self.settings.trading.capital,
            cash=self.paper.cash,
            realized_pnl_today=self.journal.realized_pnl(today),
            realized_pnl_week=self.journal.realized_pnl(),
            peak_equity=self.settings.trading.capital,
            kill_switch=self.kill.active(),
            open_positions=positions,
            trades_today=self.journal.count_entries(today),
        )

    def _restore_open_trades(self) -> None:
        for row in self.journal.open_trades():
            intent = OrderIntent(
                proposal_id=row["trade_id"],
                instrument=row["instrument"],
                side=row["side"],
                quantity=int(row["quantity"]),
                price=float(row["entry"]),
                product="MIS",
                idempotency_key=f"restore-{row['trade_id']}",
            )
            self.paper.place(intent, last_price=float(row["entry"]))
            for pos in self.paper.positions():
                if pos.instrument == row["instrument"]:
                    pos.average_price = float(row["entry"])
                    pos.stop_loss = float(row["stop_loss"])
                    pos.target = float(row["target"])

    def _load_market(self) -> tuple[dict[str, list[Bar]], dict[str, float]]:
        symbols = [symbol for symbol in self.settings.universe.default_symbols if symbol]
        if not symbols:
            raise RuntimeError("watchlist is empty; config/default.yaml was not loaded")
        quotes = {}
        prices: dict[str, float] = {}
        # Quote API allows batches; stay within 1 req/s by one batch call.
        batch = self.kite.quote(symbols)
        quotes.update(batch)
        for symbol, quote in batch.items():
            if quote.get("last_price") is not None:
                prices[symbol] = float(quote["last_price"])
        if not self.instruments.list_equity() or not self.instruments.nifty_options():
            self.instruments.replace_all(self.kite.instruments())
        if not self.instruments.list_equity():
            raise RuntimeError("instrument dump is empty; cannot load 5-minute candles")
        bars_by_symbol: dict[str, list[Bar]] = {}
        start = datetime.combine(now_ist().date(), datetime.min.time()).replace(tzinfo=now_ist().tzinfo)
        end = now_ist()
        missing = []
        for symbol in symbols:
            token = self.instruments.token_for(symbol)
            if token is None:
                missing.append(symbol)
                continue
            self._store_candles(symbol, token, start, end, bars_by_symbol)
        if missing:
            raise RuntimeError("missing instrument tokens: " + ", ".join(missing))
        nifty = quotes.get("NSE:NIFTY 50")
        if nifty:
            prices["NSE:NIFTY 50"] = float(nifty.get("last_price") or 0)
        self._load_option_market(prices, bars_by_symbol, start, end)
        return bars_by_symbol, prices

    def _store_candles(
        self,
        symbol: str,
        token: int,
        start: datetime,
        end: datetime,
        bars_by_symbol: dict[str, list[Bar]],
    ) -> None:
        try:
            self.candles.historical_fn = self.kite.historical_data
            self.candles.fetch_and_store(symbol, token, "5minute", lookback_days=1)
        except Exception as exc:
            log.warning("Candle fetch failed for %s: %s", symbol, exc)
        rows = self.candles.load_range(symbol, "5minute", start, end)
        bars_by_symbol[symbol] = _bars_from_rows(rows)
        time.sleep(1.0 / max(self.settings.kite.historical_rps, 1))

    def _load_option_market(
        self,
        prices: dict[str, float],
        bars_by_symbol: dict[str, list[Bar]],
        start: datetime,
        end: datetime,
    ) -> None:
        spot = float(prices.get("NSE:NIFTY 50") or 0)
        if spot <= 0:
            log.warning("Nifty spot missing; skipping option scan")
            return
        try:
            rows = candidate_rows(self.instruments, spot, now_ist().date())
            symbols = [option_instrument(row) for row in rows]
            held = [
                pos.instrument
                for pos in self.paper.positions()
                if str(pos.instrument).startswith("NFO:")
            ]
            quote_symbols = list(dict.fromkeys(symbols + held))
            if not quote_symbols:
                log.warning("No nearby Nifty option contracts found")
                return
            quotes = self.kite.quote(quote_symbols)
            for symbol, quote in quotes.items():
                if quote.get("last_price") is not None:
                    prices[symbol] = float(quote["last_price"])
            chosen = pick_affordable(rows, prices, spot)
            load_symbols = list(dict.fromkeys([option_instrument(row) for row in chosen] + held))
            for symbol in load_symbols:
                token = self.instruments.token_for(symbol)
                if token is None:
                    log.warning("Missing option token for %s", symbol)
                    continue
                self._store_candles(symbol, token, start, end, bars_by_symbol)
        except Exception as exc:
            log.warning("Option market load failed: %s", exc)
