"""Paper session: Nifty and Bank Nifty CE/PE, morning momentum, afternoon MTF plan."""

from __future__ import annotations

import logging
import threading
import time
from datetime import date, datetime, time as dt_time, timedelta
from typing import Any
from uuid import uuid4

from pydantic import ValidationError

from trader.agents.chart import ChartAnalyst
from trader.agents.pipeline import ResearchPipeline
from trader.backtest.costs import apply_slippage
from trader.clock import get_clock, now_ist
from trader.config import get_settings
from trader.data.calendar import TradingCalendar
from trader.data.candles import CandleLoader, is_bar_complete
from trader.data.instruments import InstrumentStore
from trader.db import audit, kv_get, kv_set
from trader.execution.broker import OrderIntent, Position
from trader.execution.kite_client import KiteGateway
from trader.execution.paper import PaperBroker
from trader.ops.kill_switch import KillSwitch
from trader.paper.account import mark_account, recover_paper_account
from trader.paper.journal import PaperJournal
from trader.paper.quality import evaluate_quality
from trader.paper.quotes import parse_quote, quote_last, validate_entry_quote
from trader.paper.status import enrich_snapshot
from trader.risk.engine import OpenRisk, RiskEngine, RiskState
from trader.schemas.cards import RegimeTag
from trader.strategy.futures import (
    futures_instrument,
    futures_vwap_bars,
    mark_vwap_unavailable,
    near_month_future,
)
from trader.strategy.options import (
    BANKNIFTY,
    INDEX_SPOTS,
    NIFTY,
    candidate_rows,
    option_instrument,
    option_underlying,
    pick_affordable,
)
from trader.strategy.regime import (
    classify_regime,
    effective_option_regime,
    refresh_regime_from_bars,
)
from trader.strategy.setups import Bar, SetupEngine, UnderlyingSignal

log = logging.getLogger(__name__)
_ACTIVE_PAPER_LOOP: "PaperSession | None" = None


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
        self.charts = ChartAnalyst()
        self.setups = SetupEngine()
        self.risk = RiskEngine()
        self.kill = KillSwitch()
        self.instruments = InstrumentStore()
        self.candles = CandleLoader()
        self._stop = threading.Event()
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self.status = "idle"
        self.last_error: str | None = None
        self._trade_date: str | None = None
        self._book: dict[str, Any] = {}
        self._marks: dict[str, Any] = {}
        self._peak_equity = float(self.settings.trading.capital)
        self._reconcile_ok = True
        self._active_signals: set[tuple[str, str, str]] = set()
        self._current_regime: dict[str, Any] | None = None
        self._selected_contracts: list[dict[str, Any]] = []
        self._restore_account()

    def snapshot(self) -> dict[str, Any]:
        today = self._trade_date or self.calendar.session_date().isoformat()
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
            "cash": None if self._book.get("cash") is None else round(self.paper.cash, 2),
            "realized_pnl": None if self._book.get("realized_pnl") is None else round(self.paper.realized_pnl, 2),
            "unrealized_pnl": None if self._marks.get("unrealized_pnl") is None else round(float(self._marks["unrealized_pnl"]), 2),
            "net_daily_pnl": self._net_daily_pnl(today),
            "liquidation_value": None if self._marks.get("liquidation_value") is None else round(float(self._marks["liquidation_value"]), 2),
            "equity": None if self._marks.get("equity") is None else round(float(self._marks["equity"]), 2),
            "peak_equity": round(self._peak_equity, 2),
            "drawdown_pct": self._drawdown_pct(),
            "charges": round(float(self._book.get("charges") or 0.0), 2),
            "reconcile_ok": self._reconcile_ok,
            "risk_complete": bool(self._marks.get("complete", not self.paper.positions())),
            "missing_marks": list(
                self._marks.get("missing")
                or ([pos.instrument for pos in self.paper.positions()] if self.paper.positions() and not self._marks else [])
            ),
            "risk_status": (
                "complete"
                if bool(self._marks.get("complete", not self.paper.positions()))
                else "incomplete"
            ),
            "trades": trades,
            "recent": self.journal.recent(100),
            "weekly_halt_enabled": self.settings.risk.weekly_halt_enabled,
            "research_ready": bool(kv_get(f"paper_research_{today}")),
            "regime": self._current_regime or (self.research.report_on(today) or {}).get("regime"),
            "afternoon_plan": kv_get(f"paper_mtf_{today}"),
            "selected_contracts": self._selected_contracts or (kv_get(f"paper_selection_{today}") or []),
            "recent_signals": self.journal.signals_on(today, limit=25),
            "instruments_refresh": kv_get("instruments_refresh"),
            "instruments_stale": self.instruments.is_stale(date.fromisoformat(today)),
            "updated_at": now_ist().isoformat(),
            "start_date": self.settings.paper.start_date,
        }
        return enrich_snapshot(payload)

    def start_background(self) -> None:
        global _ACTIVE_PAPER_LOOP
        if self._thread and self._thread.is_alive():
            return
        if (
            _ACTIVE_PAPER_LOOP is not None
            and _ACTIVE_PAPER_LOOP is not self
            and _ACTIVE_PAPER_LOOP._thread
            and _ACTIVE_PAPER_LOOP._thread.is_alive()
        ):
            log.error("paper loop already running in this process")
            return
        self._thread = threading.Thread(target=self._loop, name="paper-session", daemon=True)
        self._thread.start()
        _ACTIVE_PAPER_LOOP = self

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

    def emergency_flatten(
        self,
        reason: str = "emergency flatten",
        prices: dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> dict:
        with self._lock:
            ts = now_ist(now)
            self._trade_date = ts.date().isoformat()
            if prices is None:
                prices = self._quotes_for_open_positions()
            self._flatten(prices or {}, reason, ts)
            self.status = "killed" if self.kill.active() else self.status
            kv_set("paper_status", self.snapshot())
            return self.snapshot()

    def step(
        self,
        now: datetime | None = None,
        bars_by_symbol: dict[str, list[Bar]] | None = None,
        prices: dict[str, Any] | None = None,
        report: dict | None = None,
    ) -> dict:
        with self._lock:
            return self._step(now=now, bars_by_symbol=bars_by_symbol, prices=prices, report=report)

    def _step(
        self,
        now: datetime | None = None,
        bars_by_symbol: dict[str, list[Bar]] | None = None,
        prices: dict[str, Any] | None = None,
        report: dict | None = None,
    ) -> dict:
        ts = now_ist(now)
        today = ts.date().isoformat()
        self._trade_date = today
        start_date = self.settings.paper.start_date
        if bars_by_symbol is None and start_date and today < start_date:
            self.status = "waiting_until_start_date"
            return self.snapshot()
        if not self.calendar.is_trading_day(ts.date()):
            self.status = "market_closed"
            return self.snapshot()

        live_data = bars_by_symbol is None
        if live_data:
            if not self.kite.store.load():
                if self.kill.active():
                    self._flatten(prices or {}, "kill switch", ts)
                    self.status = "killed"
                    return self.snapshot()
                self.status = "waiting_for_kite_login"
                return self.snapshot()
            self.status = "loading_market_data"
            try:
                loaded_bars, loaded_prices = self._load_market(now=ts)
                bars_by_symbol = loaded_bars
                prices = loaded_prices if prices is None else {**loaded_prices, **prices}
            except Exception as exc:
                self.last_error = str(exc)
                if self.kill.active():
                    self._flatten(prices or self._quotes_for_open_positions(), "kill switch", ts)
                    self.status = "killed"
                    return self.snapshot()
                self.status = "waiting_for_market_data"
                return self.snapshot()

        prices = prices or {}
        bars_by_symbol = self._completed_bars(bars_by_symbol or {}, ts)
        if not self._book.get("established", True):
            if self.kill.active():
                self.status = "killed"
            else:
                self.status = "reconcile_error"
            return self.snapshot()
        self._refresh_marks(prices)
        if self.kill.active():
            self._flatten(prices, "kill switch", ts)
            self._refresh_marks(prices)
            self.status = "killed"
            return self.snapshot()

        if self.clock.should_flatten_options(ts):
            self._manage_exits(prices, ts, force_flatten=True)
            self._refresh_marks(prices)
            if self.paper.positions():
                self.status = "managing_open_trade"
            else:
                self.status = "flattened"
                self._save_day_analysis(today, self.research.report_on(today), afternoon_plan=kv_get(f"paper_mtf_{today}"))
            kv_set("paper_status", self.snapshot())
            return self.snapshot()

        self._manage_exits(
            prices,
            ts,
            force_flatten=False,
            flatten_cash=self.clock.should_flatten_cash(ts),
        )
        self._refresh_marks(prices)
        if not self.clock.can_enter(ts):
            self.status = "managing_open_trade" if self.paper.positions() else "waiting_for_entry_window"
            return self.snapshot()
        if not self._reconcile_ok:
            self.status = "reconcile_error"
            return self.snapshot()
        if self.paper.positions() and not self._marks.get("complete", False):
            self.status = "risk_incomplete"
            return self.snapshot()

        if report is None:
            report = self._ensure_research(today, bars_by_symbol, prices, now=ts)
            if not report:
                self.status = "researching"
                return self.snapshot()
            report = self._maybe_refresh_regime(today, report, bars_by_symbol, ts)
        else:
            if report.get("regime"):
                self._current_regime = dict(report["regime"])

        if self.journal.count_entries(today) >= self.settings.paper.max_trades_per_day:
            self.status = "daily_cap_reached"
            return self.snapshot()
        if len(self.paper.positions()) >= self.settings.paper.max_open_positions:
            self.status = "managing_open_trade"
            return self.snapshot()

        self._maybe_enter(today, report, bars_by_symbol, prices, ts)
        self._sync_decision_context(today, report)
        kv_set("paper_status", self.snapshot())
        return self.snapshot()

    def _ensure_research(
        self,
        today: str,
        bars_by_symbol: dict[str, list[Bar]],
        prices: dict[str, Any],
        now: datetime | None = None,
    ) -> dict | None:
        ts = now_ist(now)
        cached = kv_get(f"paper_research_{today}")
        if cached:
            latest = self.research.report_on(today) or self.research.latest_report()
            if latest and latest.get("trade_date") == today:
                if latest.get("regime"):
                    self._current_regime = dict(latest["regime"])
                return latest
        nifty_bars = bars_by_symbol.get(NIFTY) or []
        initial_regime, _changed, _reason = refresh_regime_from_bars(
            today,
            nifty_bars,
            current=None,
            now=ts,
        )
        report = self.research.run(
            today,
            bars_by_symbol=bars_by_symbol,
            nifty_change_pct=initial_regime.nifty_change_pct,
        )
        high_event = any(
            card.get("materiality") == "material" for card in (report.get("event_cards") or [])
        )
        if not high_event:
            report["regime"] = initial_regime.model_dump()
            self.research.update_report(report)
        self._current_regime = dict(report["regime"])
        kv_set(
            f"paper_research_{today}",
            {
                "report_id": report["report_id"],
                "at": ts.isoformat(),
                "regime_refreshed_at": ts.isoformat(),
            },
        )
        self._save_day_analysis(today, report)
        self.status = "research_ready"
        return report

    def _maybe_refresh_regime(
        self,
        today: str,
        report: dict,
        bars_by_symbol: dict[str, list[Bar]],
        now: datetime,
    ) -> dict:
        raw_meta = kv_get(f"paper_research_{today}")
        meta = dict(raw_meta) if isinstance(raw_meta, dict) else {}
        last_iso = meta.get("regime_refreshed_at") or meta.get("at")
        interval = timedelta(minutes=max(int(self.settings.paper.regime_refresh_minutes), 1))
        if last_iso:
            try:
                last_at = now_ist(datetime.fromisoformat(str(last_iso)))
                if now - last_at < interval:
                    if report.get("regime"):
                        self._current_regime = dict(report["regime"])
                    return report
            except ValueError:
                pass
        current_payload = report.get("regime") or {}
        current = RegimeTag(**current_payload) if current_payload else None
        high_event = any(
            card.get("materiality") == "material" for card in (report.get("event_cards") or [])
        )
        nifty_bars = bars_by_symbol.get(NIFTY) or []
        updated, changed, reason = refresh_regime_from_bars(
            today,
            nifty_bars,
            current=current,
            high_event=high_event,
            now=now,
        )
        report = dict(report)
        report["regime"] = updated.model_dump()
        self._current_regime = dict(report["regime"])
        self.research.update_report(report)
        meta = dict(meta)
        meta["regime_refreshed_at"] = now.isoformat()
        kv_set(f"paper_research_{today}", meta)
        self._save_day_analysis(today, report)
        if changed:
            audit(
                "regime_transition",
                {
                    "trade_date": today,
                    "from": current.regime if current else None,
                    "to": updated.regime,
                    "nifty_change_pct": updated.nifty_change_pct,
                    "regime_confidence": updated.regime_confidence,
                    "reason": reason,
                    "at": now.isoformat(),
                },
            )
        return report

    def _afternoon_plan(
        self,
        today: str,
        bars_by_symbol: dict[str, list[Bar]],
        now: datetime,
    ) -> dict | None:
        slot = now.replace(minute=(now.minute // 30) * 30, second=0, microsecond=0).strftime("%H:%M")
        cached = kv_get(f"paper_mtf_{today}")
        if cached and cached.get("slot") == slot:
            return cached
        nifty_bars = bars_by_symbol.get(NIFTY) or []
        bank_bars = bars_by_symbol.get(BANKNIFTY) or nifty_bars
        if len(nifty_bars) < 6:
            return cached
        nifty_vwap, nifty_vwap_ok = self._futures_vwap_bars("NIFTY", bars_by_symbol, now)
        bank_vwap, bank_vwap_ok = self._futures_vwap_bars("BANKNIFTY", bars_by_symbol, now)
        plan = self.charts.plan(
            nifty_bars,
            bank_bars,
            nifty_vwap_bars=nifty_vwap,
            bank_vwap_bars=bank_vwap,
            nifty_vwap_available=nifty_vwap_ok,
            bank_vwap_available=bank_vwap_ok,
            now=now,
        )
        plan["nifty_futures"] = self._near_month_symbol("NIFTY", now)
        plan["banknifty_futures"] = self._near_month_symbol("BANKNIFTY", now)
        plan["slot"] = slot
        plan["trade_date"] = today
        kv_set(f"paper_mtf_{today}", plan)
        self._save_day_analysis(today, self.research.report_on(today), afternoon_plan=plan)
        audit("paper_afternoon_plan", {"slot": slot, "source": plan.get("source"), "nifty": plan.get("nifty", {}).get("prefer"), "banknifty": plan.get("banknifty", {}).get("prefer")})
        return plan

    def _maybe_enter(
        self,
        today: str,
        report: dict,
        bars_by_symbol: dict[str, list[Bar]],
        prices: dict[str, Any],
        now: datetime,
    ) -> None:
        if self.kill.active():
            self.status = "killed"
            return
        if not self._reconcile_ok:
            self.status = "reconcile_error"
            return
        regime_payload = report.get("regime") or {}
        regime = RegimeTag(**regime_payload) if regime_payload else classify_regime(today, None)
        self._current_regime = regime.model_dump()
        held = {p.instrument for p in self.paper.positions()}
        slots = min(
            self.settings.paper.max_open_positions - len(held),
            self.settings.paper.max_trades_per_day - self.journal.count_entries(today),
        )
        if slots <= 0:
            self.status = "managing_open_trade" if held else "daily_cap_reached"
            return
        afternoon_plan = None
        if self.clock.is_afternoon(now):
            afternoon_plan = self._afternoon_plan(today, bars_by_symbol, now)
            if afternoon_plan:
                report = dict(report)
                report["afternoon_plan"] = afternoon_plan
        candidates = []
        observed_signals: set[tuple[str, str, str]] = set()
        first_trade = self.journal.count_entries(today) == 0
        underlying_signals: dict[str, list[UnderlyingSignal]] = {}
        for instrument in self._scan_option_symbols(bars_by_symbol, prices):
            if instrument in held:
                continue
            spot = BANKNIFTY if option_underlying(instrument) == "BANKNIFTY" else NIFTY
            spot_bars = bars_by_symbol.get(spot) or []
            if len(spot_bars) < 4:
                continue
            effective_regime = effective_option_regime(regime, afternoon_plan, instrument)
            if spot not in underlying_signals:
                vwap_bars, _vwap_ok = self._futures_vwap_bars(option_underlying(instrument), bars_by_symbol, now)
                underlying_signals[spot] = self.setups.evaluate_underlying(
                    spot,
                    spot_bars,
                    effective_regime,
                    now=now,
                    vwap_bars=vwap_bars,
                )
            entry = self._option_entry_price(instrument, prices, bars_by_symbol.get(instrument) or [])
            if entry is None:
                continue
            for signal in underlying_signals[spot]:
                if signal.direction != self._direction_of(instrument):
                    continue
                try:
                    proposal = self.setups.option_proposal(instrument, entry, signal, spot, now)
                except ValidationError as exc:
                    log.warning("paper_proposal_invalid instrument=%s error=%s", instrument, exc)
                    audit("paper_skip", {"instrument": instrument, "reasons": [str(exc)]})
                    continue
                key = self._signal_key(instrument, proposal.setup)
                observed_signals.add(key)
                ok, reasons, packet = evaluate_quality(proposal, report, spot_bars, first_trade)
                if not ok:
                    audit("paper_skip", {"instrument": instrument, "reasons": reasons, "setup": proposal.setup})
                    self._record_signal(
                        today=today,
                        now=now,
                        instrument=instrument,
                        strategy=proposal.setup,
                        signal_bar_ts=spot_bars[-1].ts.isoformat(),
                        prices=prices,
                        regime=effective_regime,
                        status="rejected",
                        reason="; ".join(reasons),
                    )
                    continue
                if afternoon_plan:
                    packet["afternoon_plan"] = {
                        "source": afternoon_plan.get("source"),
                        "nifty": (afternoon_plan.get("nifty") or {}).get("prefer"),
                        "banknifty": (afternoon_plan.get("banknifty") or {}).get("prefer"),
                    }
                candidates.append((proposal, packet, spot_bars, effective_regime))
        # Clear previously active signals that are no longer firing.
        self._active_signals.intersection_update(observed_signals)
        if not candidates:
            self.status = "managing_open_trade" if held else "no_quality_setup"
            return
        candidates.sort(key=lambda item: (item[0].confidence, item[1]["reward_risk"]), reverse=True)
        entered = 0
        rejected = False
        taken = set(held)
        for proposal, packet, bars, effective_regime in candidates:
            if entered >= slots:
                break
            if proposal.instrument in taken:
                continue
            signal_bar_ts = bars[-1].ts.isoformat() if bars else ""
            if self._enter_option(
                today,
                proposal,
                packet,
                prices,
                effective_regime,
                now,
                signal_bar_ts=signal_bar_ts,
            ):
                taken.add(proposal.instrument)
                entered += 1
            else:
                rejected = True
        if entered:
            self.status = "in_trade"
        elif held:
            self.status = "managing_open_trade"
        elif rejected:
            self.status = "risk_rejected"
        else:
            self.status = "no_quality_setup"

    def _enter_option(
        self,
        today: str,
        proposal,
        packet: dict,
        prices: dict[str, Any],
        regime: RegimeTag,
        now: datetime,
        signal_bar_ts: str = "",
    ) -> bool:
        with self._lock:
            underlying, strategy, direction = self._signal_key(proposal.instrument, proposal.setup)
            sig_key = (underlying, strategy, direction)

            ok_contract, contract_reason, contract_row = self.instruments.validate_contract(
                proposal.instrument, today=now.date()
            )
            expiry = str((contract_row or {}).get("expiry") or "")[:10] or None
            if not ok_contract:
                reason = contract_reason or "invalid or expired option contract"
                audit("paper_skip", {"instrument": proposal.instrument, "reasons": [reason]})
                self._record_signal(
                    today=today,
                    now=now,
                    instrument=proposal.instrument,
                    expiry=expiry,
                    strategy=proposal.setup,
                    signal_bar_ts=signal_bar_ts,
                    prices=prices,
                    regime=regime,
                    status="rejected",
                    reason=reason,
                )
                return False

            if proposal.instrument in self.journal.traded_instruments_on(today):
                reason = "same contract already traded today"
                audit("paper_skip", {"instrument": proposal.instrument, "reasons": [reason]})
                self._record_signal(
                    today=today,
                    now=now,
                    instrument=proposal.instrument,
                    expiry=expiry,
                    strategy=proposal.setup,
                    signal_bar_ts=signal_bar_ts,
                    prices=prices,
                    regime=regime,
                    status="rejected",
                    reason=reason,
                )
                return False

            open_keys = {
                (option_underlying(pos.instrument), self._direction_of(pos.instrument))
                for pos in self.paper.positions()
            }
            if (
                sig_key in self._active_signals
                or (underlying, direction) in open_keys
                or (
                    signal_bar_ts
                    and self.journal.has_signal_attempt(today, underlying, strategy, direction, signal_bar_ts)
                )
            ):
                reason = f"duplicate active signal for {underlying} {strategy} {direction}"
                audit("paper_skip", {"instrument": proposal.instrument, "reasons": [reason]})
                self._record_signal(
                    today=today,
                    now=now,
                    instrument=proposal.instrument,
                    expiry=expiry,
                    strategy=proposal.setup,
                    signal_bar_ts=signal_bar_ts,
                    prices=prices,
                    regime=regime,
                    status="rejected",
                    reason=reason,
                )
                return False

            cooldown_min = int(self.settings.paper.stop_loss_cooldown_minutes or 0)
            if cooldown_min > 0:
                last_sl = self.journal.last_stop_loss_at(today, underlying, direction)
                if last_sl is not None and (now - last_sl) < timedelta(minutes=cooldown_min):
                    until = (last_sl + timedelta(minutes=cooldown_min)).strftime("%H:%M:%S")
                    reason = f"stop-loss cooldown active for {underlying} {direction} until {until}"
                    audit("paper_skip", {"instrument": proposal.instrument, "reasons": [reason]})
                    self._record_signal(
                        today=today,
                        now=now,
                        instrument=proposal.instrument,
                        expiry=expiry,
                        strategy=proposal.setup,
                        signal_bar_ts=signal_bar_ts,
                        prices=prices,
                        regime=regime,
                        status="rejected",
                        reason=reason,
                    )
                    return False

            check = validate_entry_quote(prices.get(proposal.instrument), now=now)
            if not check.ok or check.quote.ask is None:
                reason = check.reason or "no valid bid/ask for paper entry"
                log.warning(
                    "paper_entry_quote_rejected instrument=%s bid=%s ask=%s spread_pct=%s reason=%s",
                    proposal.instrument,
                    check.quote.bid,
                    check.quote.ask,
                    check.spread_pct,
                    reason,
                )
                audit(
                    "paper_skip",
                    {
                        "instrument": proposal.instrument,
                        "spread_pct": check.spread_pct,
                        "reasons": [reason],
                    },
                )
                self._record_signal(
                    today=today,
                    now=now,
                    instrument=proposal.instrument,
                    expiry=expiry,
                    strategy=proposal.setup,
                    signal_bar_ts=signal_bar_ts,
                    prices=prices,
                    regime=regime,
                    status="rejected",
                    reason=reason,
                    quote_check=check,
                )
                return False

            quote = check.quote
            option_lot = self.instruments.lot_size_for(proposal.instrument)
            master_lot = int((contract_row or {}).get("lot_size") or 0)
            if option_lot is None or master_lot <= 0 or option_lot != master_lot:
                reason = "invalid or mismatched option lot size"
                audit("paper_skip", {"instrument": proposal.instrument, "reasons": [reason]})
                self._record_signal(
                    today=today,
                    now=now,
                    instrument=proposal.instrument,
                    expiry=expiry,
                    strategy=proposal.setup,
                    signal_bar_ts=signal_bar_ts,
                    prices=prices,
                    regime=regime,
                    status="rejected",
                    reason=reason,
                    quote_check=check,
                )
                return False
            if option_lot <= 0:
                reason = "invalid option lot size"
                audit("paper_skip", {"instrument": proposal.instrument, "reasons": [reason]})
                self._record_signal(
                    today=today,
                    now=now,
                    instrument=proposal.instrument,
                    expiry=expiry,
                    strategy=proposal.setup,
                    signal_bar_ts=signal_bar_ts,
                    prices=prices,
                    regime=regime,
                    status="rejected",
                    reason=reason,
                    quote_check=check,
                )
                return False

            ask_fill = apply_slippage(float(quote.ask), proposal.side)
            decision = self.risk.evaluate(
                proposal,
                self._risk_state(today, prices),
                regime=regime,
                last_price=ask_fill,
                option_lot=option_lot,
                now=now,
            )
            if decision.action == "reject" or decision.quantity <= 0:
                reason = "; ".join(decision.reasons) or "risk rejected"
                audit("paper_risk_reject", decision.model_dump())
                self._record_signal(
                    today=today,
                    now=now,
                    instrument=proposal.instrument,
                    expiry=expiry,
                    strategy=proposal.setup,
                    signal_bar_ts=signal_bar_ts,
                    prices=prices,
                    regime=regime,
                    status="rejected",
                    reason=reason,
                    quote_check=check,
                )
                return False
            intent = OrderIntent(
                proposal_id=proposal.proposal_id,
                instrument=proposal.instrument,
                side=proposal.side,
                quantity=decision.quantity,
                price=quote.ask,
                product="MIS",
                idempotency_key=proposal.proposal_id,
            )
            self.paper.place(intent, last_price=quote.ask)
            fill_px = self.paper.fills[-1].price
            stop_pct = self.settings.paper.option_stop_pct / 100.0
            target_pct = self.settings.paper.option_target_pct / 100.0
            stop_loss = round(fill_px * (1.0 - stop_pct), 2)
            target = round(fill_px * (1.0 + target_pct), 2)
            for pos in self.paper.positions():
                if pos.instrument == proposal.instrument:
                    pos.stop_loss = stop_loss
                    pos.target = target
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
                    "stop_loss": stop_loss,
                    "target": target,
                    "opened_at": now.isoformat(),
                    "research": {
                        "thesis": proposal.thesis,
                        "invalidation": proposal.invalidation,
                        "quality": packet,
                        "risk": decision.model_dump(),
                        "expiry": expiry,
                        "bid": quote.bid,
                        "ask": quote.ask,
                        "spread_pct": check.spread_pct,
                        "regime": regime.regime,
                    },
                }
            )
            self._active_signals.add(sig_key)
            self._record_signal(
                today=today,
                now=now,
                instrument=proposal.instrument,
                expiry=expiry,
                strategy=proposal.setup,
                signal_bar_ts=signal_bar_ts,
                prices=prices,
                regime=regime,
                status="entered",
                reason="entered",
                quote_check=check,
            )
            kv_set("paper_open_trade_id", trade_id)
            audit(
                "paper_entry",
                {
                    "trade_id": trade_id,
                    "instrument": proposal.instrument,
                    "qty": decision.quantity,
                    "spread_pct": check.spread_pct,
                },
            )
            self._sync_book_from_broker()
            return True

    def _manage_exits(
        self,
        prices: dict[str, Any],
        now: datetime,
        force_flatten: bool,
        flatten_cash: bool = False,
        flatten_reason: str = "flatten",
    ) -> None:
        open_rows = {row["instrument"]: row for row in self.journal.open_trades()}
        for pos in list(self.paper.positions()):
            quote = parse_quote(prices.get(pos.instrument))
            row = open_rows.get(pos.instrument)
            stop = pos.stop_loss if pos.stop_loss is not None else (row or {}).get("stop_loss")
            target = pos.target if pos.target is not None else (row or {}).get("target")
            reason = None
            flags = None
            long = pos.quantity > 0
            is_option = pos.book == "index_option" or str(pos.instrument).startswith("NFO:")
            if long:
                trigger_px = quote.bid if quote.valid_bid else quote.last
                if not quote.valid_bid:
                    flags = "no_bid_ask"
            else:
                trigger_px = quote.ask if quote.valid_ask else quote.last
                if not quote.valid_ask:
                    flags = "no_bid_ask"
            if trigger_px is None:
                self.last_error = (
                    f"No bid or last price for {pos.instrument}; position kept open"
                )
                audit(
                    "paper_exit_blocked",
                    {
                        "instrument": pos.instrument,
                        "reason": "missing bid and last price",
                    },
                )
                log.warning(self.last_error)
                continue
            exit_px = float(trigger_px)
            cash_flatten_due = flatten_cash or self.clock.should_flatten_cash(now)
            option_flatten_due = self.clock.should_flatten_options(now)
            if force_flatten or (is_option and option_flatten_due) or ((not is_option) and cash_flatten_due):
                reason = flatten_reason
            elif stop is not None and ((long and trigger_px <= stop) or ((not long) and trigger_px >= stop)):
                reason = "stop"
            elif target is not None and ((long and trigger_px >= target) or ((not long) and trigger_px <= target)):
                reason = "target"
                if long:
                    exit_px = min(float(trigger_px), float(target))
                else:
                    exit_px = max(float(trigger_px), float(target))
            if not reason:
                continue
            self._close_position(pos, exit_px, reason, row, flags, now=now)

    def _close_position(
        self,
        pos: Position,
        exit_px: float,
        reason: str,
        row: dict | None,
        flags: str | None = None,
        now: datetime | None = None,
    ) -> None:
        if row is None:
            row = self.journal.open_trade_for(pos.instrument)
        if not row:
            self.last_error = (
                f"Refusing to close {pos.instrument}: no open journal trade to synchronize"
            )
            log.error(
                "paper_journal_close_missing instrument=%s reason=%s",
                pos.instrument,
                reason,
            )
            audit(
                "paper_journal_close_missing",
                {"instrument": pos.instrument, "reason": reason},
            )
            return
        before = self.paper.realized_pnl
        side = "SELL" if pos.quantity > 0 else "BUY"
        intent = OrderIntent(
            proposal_id=pos.proposal_id or "exit",
            instrument=pos.instrument,
            side=side,
            quantity=abs(pos.quantity),
            price=exit_px,
            product=pos.product,
            idempotency_key=f"exit-{pos.instrument}-{reason}-{now_ist(now).isoformat()}",
        )
        self.paper.place(intent, last_price=exit_px)
        fill_px = self.paper.fills[-1].price
        pnl = self.paper.realized_pnl - before
        self.journal.close_trade(
            row["trade_id"], fill_px, pnl, reason, flags=flags, closed_at=now
        )
        audit("paper_exit", {"instrument": pos.instrument, "reason": reason, "pnl": pnl, "flags": flags})
        self._sync_book_from_broker()
        self.status = "flat"

    def _save_day_analysis(
        self,
        today: str,
        report: dict | None,
        afternoon_plan: dict | None = None,
    ) -> None:
        report = report or {}
        regime = report.get("regime") or {}
        analysis = {
            "saved_at": now_ist().isoformat(),
            "regime": regime,
            "watchlist": report.get("watchlist") or {},
            "technical_views": report.get("technical_views") or [],
            "event_cards": report.get("event_cards") or [],
            "notes": report.get("notes"),
            "afternoon_plan": afternoon_plan or kv_get(f"paper_mtf_{today}"),
            "pnl": round(self.journal.realized_pnl(today), 2),
            "trades": self.journal.count_entries(today),
        }
        self.journal.save_day_analysis(today, analysis)

    def _flatten(self, prices: dict[str, Any], reason: str, now: datetime | None = None) -> None:
        self._manage_exits(
            prices,
            now_ist(now),
            force_flatten=True,
            flatten_reason=reason,
        )
        remaining = self.paper.positions()
        if remaining:
            names = ", ".join(pos.instrument for pos in remaining)
            self.last_error = f"Flatten incomplete; no valid exit quote for {names}"
            log.warning(
                "paper_flatten_incomplete reason=%s instruments=%s",
                reason,
                names,
            )
            audit(
                "paper_flatten_incomplete",
                {"reason": reason, "instruments": [pos.instrument for pos in remaining]},
            )

    def _quotes_for_open_positions(self) -> dict[str, Any]:
        symbols = [pos.instrument for pos in self.paper.positions()]
        if not symbols:
            return {}
        try:
            if not self.kite.store.load():
                log.warning("paper_flatten_blocked reason=kite_session_missing instruments=%s", ",".join(symbols))
                return {}
            return self.kite.quote(symbols)
        except Exception as exc:
            log.warning("paper_flatten_quote_failed instruments=%s error=%s", ",".join(symbols), exc)
            return {}

    def _completed_bars(
        self, bars_by_symbol: dict[str, list[Bar]], now: datetime
    ) -> dict[str, list[Bar]]:
        completed: dict[str, list[Bar]] = {}
        for symbol, bars in bars_by_symbol.items():
            kept = []
            for bar in bars:
                local = now_ist(bar.ts)
                if local.date() != now.date():
                    continue
                if local.time() < dt_time(9, 15) or local.time() >= dt_time(15, 30):
                    continue
                if is_bar_complete(bar.ts, now, 5):
                    kept.append(bar)
            completed[symbol] = kept
        return completed

    def _risk_state(self, today: str, prices: dict[str, Any] | None = None) -> RiskState:
        if prices is not None:
            self._refresh_marks(prices)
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
        incomplete = (not self._reconcile_ok) or (
            bool(self.paper.positions()) and not self._marks.get("complete", False)
        )
        reason = None
        if not self._reconcile_ok:
            reason = self.last_error or "account reconciliation failed"
        elif incomplete:
            missing = ", ".join(self._marks.get("missing") or [])
            reason = f"risk state incomplete; missing marks for {missing}" if missing else "risk state incomplete"
        unrealized = self._marks.get("unrealized_pnl")
        return RiskState(
            capital=self.settings.trading.capital,
            cash=self.paper.cash,
            realized_pnl_today=self.journal.realized_pnl(today),
            realized_pnl_week=self.journal.realized_pnl(),
            unrealized_pnl=0.0 if unrealized is None else float(unrealized),
            peak_equity=self._peak_equity,
            kill_switch=self.kill.active(),
            halted=not self._reconcile_ok,
            halt_reason=None if self._reconcile_ok else (self.last_error or "account reconciliation failed"),
            incomplete=incomplete,
            incomplete_reason=reason,
            open_positions=positions,
            trades_today=self.journal.count_entries(today),
        )

    def _restore_account(self) -> None:
        capital = float(self.settings.trading.capital)
        book = recover_paper_account(capital, self.journal.all_trades(), self.journal.path)
        self._book = book
        if not book.get("established", True):
            self._reconcile_ok = False
            detail = "; ".join(book["discrepancies"]) or "account state cannot be established"
            self.last_error = f"Account reconciliation failed: {detail}"
            self.status = "reconcile_error"
            log.error("paper_reconcile_failed detail=%s", detail)
            audit("paper_reconcile_failed", {"discrepancies": book["discrepancies"], "cash": book["cash"]})
            self._marks = {
                "complete": False,
                "unrealized_pnl": None,
                "liquidation_value": None,
                "equity": None,
                "missing": [],
            }
            return
        self.paper.reset(capital)
        for row in book["open_positions"]:
            self.paper.restore_open_position(
                trade_id=row["trade_id"],
                instrument=row["instrument"],
                side=row["side"],
                quantity=int(row["quantity"]),
                entry=float(row["entry"]),
                stop_loss=float(row["stop_loss"]),
                target=float(row["target"]),
            )
        self.paper.realized_pnl = float(book["realized_pnl"])
        self.paper.cash = float(book["cash"])
        stored_peak = kv_get("paper_peak_equity", None, self.journal.path)
        realized_equity = capital + float(book["realized_pnl"])
        if stored_peak is None:
            self._peak_equity = max(capital, realized_equity)
        else:
            self._peak_equity = max(float(stored_peak), capital)
        if realized_equity > self._peak_equity:
            self._peak_equity = realized_equity
        kv_set("paper_peak_equity", self._peak_equity, self.journal.path)
        self._reconcile_ok = bool(book["ok"]) and self._positions_agree(book)
        if not self._reconcile_ok:
            detail = "; ".join(book["discrepancies"]) or "broker and journal positions disagree"
            self.last_error = f"Account reconciliation failed: {detail}"
            self.status = "reconcile_error"
            log.error("paper_reconcile_failed detail=%s", detail)
            audit("paper_reconcile_failed", {"discrepancies": book["discrepancies"], "cash": book["cash"]})
        self._marks = {
            "complete": not self.paper.positions(),
            "unrealized_pnl": 0.0 if not self.paper.positions() else None,
            "liquidation_value": 0.0 if not self.paper.positions() else None,
            "equity": realized_equity if not self.paper.positions() else None,
            "missing": [pos.instrument for pos in self.paper.positions()],
        }

    def _positions_agree(self, book: dict[str, Any]) -> bool:
        broker = {pos.instrument: pos for pos in self.paper.positions()}
        journal = {row["instrument"]: row for row in book["open_positions"]}
        if set(broker) != set(journal):
            book.setdefault("discrepancies", []).append("broker positions do not match journal open trades")
            return False
        for instrument, row in journal.items():
            pos = broker[instrument]
            if abs(pos.quantity) != abs(int(row["quantity"])) or abs(pos.average_price - float(row["entry"])) > 1e-6:
                book.setdefault("discrepancies", []).append(f"{instrument} restored position disagrees with journal")
                return False
        if abs(self.paper.cash - float(book["cash"])) > 1.0:
            book.setdefault("discrepancies", []).append("broker cash disagrees with reconstructed cash")
            return False
        if abs(self.paper.realized_pnl - float(book["realized_pnl"])) > 1.0:
            book.setdefault("discrepancies", []).append("broker realized P&L disagrees with journal")
            return False
        return True

    def _refresh_marks(self, prices: dict[str, Any]) -> None:
        book = {
            "cash": self.paper.cash,
            "realized_pnl": self.paper.realized_pnl,
        }
        self._marks = mark_account(book, self.paper.positions(), prices)
        if self._marks.get("complete") and self._marks.get("equity") is not None:
            equity = float(self._marks["equity"])
            if equity > self._peak_equity:
                self._peak_equity = equity
                kv_set("paper_peak_equity", self._peak_equity, self.journal.path)

    def _sync_book_from_broker(self) -> None:
        self._book = recover_paper_account(
            float(self.settings.trading.capital),
            self.journal.all_trades(),
            self.journal.path,
        )
        if not self._book.get("established", True) or self._book.get("cash") is None:
            self._reconcile_ok = False
            self.last_error = "Account reconciliation failed: " + "; ".join(self._book["discrepancies"])
            log.error("paper_reconcile_failed detail=%s", self.last_error)
            return
        if self._book["ok"] and abs(self.paper.cash - float(self._book["cash"])) <= 1.0:
            self._reconcile_ok = True
        elif not self._book["ok"]:
            self._reconcile_ok = False
            self.last_error = "Account reconciliation failed: " + "; ".join(self._book["discrepancies"])
            log.error("paper_reconcile_failed detail=%s", self.last_error)

    def _net_daily_pnl(self, today: str) -> float | None:
        realized = self.journal.realized_pnl(today)
        unrealized = self._marks.get("unrealized_pnl")
        if self.paper.positions() and unrealized is None:
            return None
        return round(realized + float(unrealized or 0.0), 2)

    def _drawdown_pct(self) -> float | None:
        equity = self._marks.get("equity")
        if equity is None or self._peak_equity <= 0:
            return None
        return round((self._peak_equity - float(equity)) / self._peak_equity * 100.0, 4)

    def _load_market(self, now: datetime | None = None) -> tuple[dict[str, list[Bar]], dict[str, Any]]:
        ts = now_ist(now)
        symbols = list(INDEX_SPOTS)
        quotes = {}
        prices: dict[str, Any] = {}
        # Quote API allows batches; stay within 1 req/s by one batch call.
        batch = self.kite.quote(symbols)
        quotes.update(batch)
        for symbol, quote in batch.items():
            if quote.get("last_price") is not None:
                prices[symbol] = quote
        self.instruments.refresh_if_needed(self.kite.instruments, today=ts.date(), now=ts)
        bars_by_symbol: dict[str, list[Bar]] = {}
        start = datetime.combine(ts.date(), datetime.min.time()).replace(tzinfo=ts.tzinfo)
        end = ts
        missing = []
        for symbol in symbols:
            token = self.instruments.token_for(symbol)
            if token is None:
                missing.append(symbol)
                continue
            self._store_candles(symbol, token, start, end, bars_by_symbol)
        if NIFTY in missing:
            raise RuntimeError("missing instrument tokens: " + ", ".join(missing))
        if missing:
            log.warning("Missing index tokens: %s", ", ".join(missing))
        nifty = quotes.get(NIFTY)
        if nifty:
            prices[NIFTY] = nifty
        bank = quotes.get(BANKNIFTY)
        if bank:
            prices[BANKNIFTY] = bank
        self._load_futures_market(bars_by_symbol, start, end, now=ts)
        self._load_option_market(prices, bars_by_symbol, start, end, now=ts)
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
            lookback = 3 if symbol in INDEX_SPOTS else 1
            self.candles.fetch_and_store(symbol, token, "5minute", lookback_days=lookback)
        except Exception as exc:
            log.warning("Candle fetch failed for %s: %s", symbol, exc)
        rows = self.candles.load_range(symbol, "5minute", start, end, completed_only=True)
        bars_by_symbol[symbol] = _bars_from_rows(rows)
        time.sleep(1.0 / max(self.settings.kite.historical_rps, 1))

    def _near_month_row(self, underlying: str, now: datetime) -> dict | None:
        rows = (
            self.instruments.banknifty_futures()
            if underlying == "BANKNIFTY"
            else self.instruments.nifty_futures()
        )
        return near_month_future(rows, now_ist(now).date())

    def _near_month_symbol(self, underlying: str, now: datetime) -> str | None:
        row = self._near_month_row(underlying, now)
        return futures_instrument(row) if row else None

    def _futures_vwap_bars(
        self,
        underlying: str,
        bars_by_symbol: dict[str, list[Bar]],
        now: datetime,
    ) -> tuple[list[Bar] | None, bool]:
        symbol = self._near_month_symbol(underlying, now)
        if not symbol:
            mark_vwap_unavailable(underlying, "near-month futures contract missing")
            return None, False
        bars, reason = futures_vwap_bars(bars_by_symbol.get(symbol), now)
        if reason:
            mark_vwap_unavailable(underlying, f"{symbol} {reason}")
            return None, False
        return bars, True

    def _load_futures_market(
        self,
        bars_by_symbol: dict[str, list[Bar]],
        start: datetime,
        end: datetime,
        now: datetime | None = None,
    ) -> None:
        ts = now_ist(now)
        for underlying in ("NIFTY", "BANKNIFTY"):
            row = self._near_month_row(underlying, ts)
            if row is None:
                mark_vwap_unavailable(underlying, "near-month futures contract missing")
                continue
            symbol = futures_instrument(row)
            token = row.get("instrument_token") or self.instruments.token_for(symbol)
            if token is None:
                mark_vwap_unavailable(underlying, f"{symbol} token missing")
                continue
            self._store_candles(symbol, int(token), start, end, bars_by_symbol)

    def _load_option_market(
        self,
        prices: dict[str, Any],
        bars_by_symbol: dict[str, list[Bar]],
        start: datetime,
        end: datetime,
        now: datetime | None = None,
    ) -> None:
        ts = now_ist(now)
        today = ts.date()
        nifty_spot = float(quote_last(prices.get(NIFTY)) or 0)
        bank_spot = float(quote_last(prices.get(BANKNIFTY)) or 0)
        try:
            rows: list[dict] = []
            if nifty_spot > 0:
                rows.extend(candidate_rows(self.instruments, nifty_spot, today, underlying="NIFTY"))
            else:
                log.warning("Nifty spot missing; skipping Nifty option scan")
            if bank_spot > 0:
                rows.extend(
                    candidate_rows(
                        self.instruments,
                        bank_spot,
                        today,
                        underlying="BANKNIFTY",
                    )
                )
            else:
                log.warning("Bank Nifty spot missing; skipping Bank Nifty option scan")
            symbols = [option_instrument(row) for row in rows]
            held = [
                pos.instrument
                for pos in self.paper.positions()
                if str(pos.instrument).startswith("NFO:")
            ]
            quote_symbols = list(dict.fromkeys(symbols + held))
            if not quote_symbols:
                log.warning("No nearby Nifty or Bank Nifty option contracts found")
                return
            quotes = self.kite.quote(quote_symbols)
            for symbol, quote in quotes.items():
                if quote is not None:
                    prices[symbol] = quote
            size_factor = float((self._current_regime or {}).get("size_factor") or 1.0)
            used_open_risk = sum(
                abs(pos.quantity) * abs(pos.average_price - (pos.stop_loss or pos.average_price))
                for pos in self.paper.positions()
            )
            diagnostics: list[dict[str, Any]] = []
            nifty_rows = [
                row
                for row in rows
                if str(row.get("name") or "") == "NIFTY"
                or (
                    str(row.get("tradingsymbol") or "").startswith("NIFTY")
                    and not str(row.get("tradingsymbol") or "").startswith("BANKNIFTY")
                )
            ]
            bank_rows = [row for row in rows if str(row.get("tradingsymbol") or "").startswith("BANKNIFTY")]
            if nifty_spot > 0:
                pick_affordable(
                    nifty_rows,
                    prices,
                    nifty_spot,
                    option_types=("CE", "PE"),
                    size_factor=size_factor,
                    cash=self.paper.cash,
                    used_open_risk=used_open_risk,
                    now=ts,
                    diagnostics=diagnostics,
                )
            if bank_spot > 0:
                pick_affordable(
                    bank_rows,
                    prices,
                    bank_spot,
                    option_types=("CE", "PE"),
                    size_factor=size_factor,
                    cash=self.paper.cash,
                    used_open_risk=used_open_risk,
                    now=ts,
                    diagnostics=diagnostics,
                )
            self._selected_contracts = diagnostics
            kv_set(f"paper_selection_{today.isoformat()}", diagnostics)
        except Exception as exc:
            log.warning("Option market load failed: %s", exc)

    def _scan_option_symbols(
        self,
        bars_by_symbol: dict[str, list[Bar]],
        prices: dict[str, Any],
    ) -> list[str]:
        symbols: list[str] = []
        for row in self._selected_contracts:
            if not row.get("selected"):
                continue
            symbol = str(row.get("instrument") or "")
            if symbol:
                symbols.append(symbol)
        if not symbols:
            for symbol in list(bars_by_symbol) + list(prices):
                text = str(symbol)
                if not text.startswith("NFO:") or "FUT" in text:
                    continue
                if text.endswith("CE") or text.endswith("PE"):
                    symbols.append(text)
        return list(dict.fromkeys(symbols))

    def _option_entry_price(
        self,
        instrument: str,
        prices: dict[str, Any],
        option_bars: list[Bar],
    ) -> float | None:
        quote = parse_quote(prices.get(instrument))
        if quote.ask is not None and quote.ask > 0:
            return float(quote.ask)
        if quote.last is not None and quote.last > 0:
            return float(quote.last)
        if option_bars:
            return float(option_bars[-1].close)
        return None

    def _direction_of(self, instrument: str) -> str:
        upper = instrument.upper()
        if upper.endswith("CE"):
            return "CE"
        if upper.endswith("PE"):
            return "PE"
        return "EQ"

    def _signal_key(self, instrument: str, strategy: str) -> tuple[str, str, str]:
        return (option_underlying(instrument), str(strategy), self._direction_of(instrument))

    def _record_signal(
        self,
        *,
        today: str,
        now: datetime,
        instrument: str,
        strategy: str | None,
        signal_bar_ts: str | None,
        prices: dict[str, Any],
        regime: RegimeTag,
        status: str,
        reason: str | None,
        expiry: str | None = None,
        quote_check=None,
    ) -> None:
        if expiry is None and ":" in instrument:
            exch, sym = instrument.split(":", 1)
            row = self.instruments.get(exch, sym)
            expiry = str((row or {}).get("expiry") or "")[:10] or None
        check = quote_check if quote_check is not None else validate_entry_quote(prices.get(instrument), now=now)
        self.journal.record_signal(
            {
                "trade_date": today,
                "recorded_at": now,
                "instrument": instrument,
                "expiry": expiry,
                "underlying": option_underlying(instrument),
                "strategy": strategy,
                "direction": self._direction_of(instrument),
                "signal_bar_ts": signal_bar_ts,
                "bid": check.quote.bid,
                "ask": check.quote.ask,
                "spread_pct": check.spread_pct,
                "regime": regime.regime,
                "status": status,
                "reason": reason,
            }
        )

    def _sync_decision_context(self, today: str, report: dict | None) -> None:
        context = {
            "trade_date": today,
            "regime": self._current_regime or (report or {}).get("regime"),
            "selected_contracts": self._selected_contracts or (kv_get(f"paper_selection_{today}") or []),
            "recent_signals": self.journal.signals_on(today, limit=25),
        }
        kv_set(f"paper_decision_context_{today}", context)
        if report and report.get("report_id"):
            updated = dict(report)
            updated["decision_context"] = context
            if context.get("regime"):
                updated["regime"] = context["regime"]
            self.research.update_report(updated)
