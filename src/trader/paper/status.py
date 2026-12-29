"""Human-readable paper session messages for the phone dashboard."""

from __future__ import annotations

from typing import Any

STATUS_COPY = {
    "idle": (
        "Starting",
        "The paper engine is starting on the server.",
        "Wait a few seconds, then refresh.",
    ),
    "waiting_until_start_date": (
        "Waiting for start date",
        "Paper trading is armed and will begin on the configured start date.",
        "Keep the Render service running.",
    ),
    "market_closed": (
        "Market closed",
        "Today is not an NSE trading day, so no paper trades will be taken.",
        "Open this page again on the next trading morning.",
    ),
    "waiting_for_kite_login": (
        "Zerodha login needed",
        "Paper trading is ready, but live quotes and 5-minute candles need today's Kite login.",
        "Tap Log in with Zerodha and complete 2FA.",
    ),
    "loading_market_data": (
        "Loading live data",
        "Zerodha is connected. The engine is downloading today's instruments, quotes, and 5-minute candles.",
        "Wait a minute, then refresh this page.",
    ),
    "waiting_for_market_data": (
        "Waiting for live data",
        "The server could not read quotes or candles from Kite yet.",
        "Check Zerodha login, then refresh in a minute.",
    ),
    "waiting_for_entry_window": (
        "Watching the open",
        "Live data is connected. Morning momentum entries start at 09:30 IST. After 11:30 the 5/10/15-minute charts set the rest-of-day side.",
        "You can close this page. The server keeps running.",
    ),
    "researching": (
        "Researching",
        "The system is building today's watchlist, regime, and news cards before the first trade.",
        "No trade is taken until research is ready.",
    ),
    "research_ready": (
        "Research ready",
        "Today's research is complete. The engine is scanning for a quality setup.",
        "A trade is taken only if a setup passes the filters.",
    ),
    "no_quality_setup": (
        "No clean setup",
        "Nifty and Bank Nifty CE/PE were scanned. Weak setups were skipped. 5 trades is a cap, not a target.",
        "Leave the page open or come back later. Scanning continues.",
    ),
    "risk_rejected": (
        "Risk blocked a setup",
        "A setup appeared, but the risk engine refused the size or the trade.",
        "No order was sent. The engine will look again on the next scan.",
    ),
    "in_trade": (
        "In a paper trade",
        "A paper F&O position is open. Exit is 5% stop, 10% target, or 15:15 IST flatten.",
        "Live Zerodha orders are still off. Scanning continues for free slots.",
    ),
    "managing_open_trade": (
        "Managing open trades",
        "Open F&O paper positions are being managed. New entries fill any free slot up to 3.",
        "Watch stop, target, and P&L on this page.",
    ),
    "daily_cap_reached": (
        "Daily cap reached",
        "Five paper trades are done for today. No more entries will be taken.",
        "Open positions still exit at stop, target, or flatten.",
    ),
    "flattened": (
        "Session flattened",
        "Paper positions were closed for the day at the flatten time.",
        "Review today's P&L below.",
    ),
    "killed": (
        "Kill switch on",
        "New entries are blocked and paper positions were flattened.",
        "Release the kill switch only if you want scanning to resume.",
    ),
    "reconcile_error": (
        "Account reconciliation failed",
        "Journal, cash, or positions disagree. New entries are blocked and records were kept for review.",
        "Inspect the paper journal and logs before restarting entries.",
    ),
    "risk_incomplete": (
        "Risk marks incomplete",
        "An open position could not be marked from available quotes. New entries are blocked.",
        "Open positions are still managed when a usable quote returns.",
    ),
    "flat": (
        "Flat",
        "The last paper trade is closed. The engine can look for the next setup.",
        "Scanning continues until 14:45 IST.",
    ),
    "error": (
        "Engine error",
        "The paper loop hit an error on the last scan.",
        "Refresh this page. If it stays red, check the Render logs.",
    ),
}


def describe_status(status: str, last_error: str | None = None) -> dict[str, str]:
    title, detail, action = STATUS_COPY.get(
        status,
        (
            status.replace("_", " ").title(),
            "Paper engine status updated.",
            "Refresh this page for the latest state.",
        ),
    )
    if last_error and status in {"error", "waiting_for_market_data"}:
        detail = f"{detail} Last error: {last_error}"
    return {"status_title": title, "status_detail": detail, "next_action": action}


def enrich_snapshot(snap: dict[str, Any]) -> dict[str, Any]:
    snap.update(describe_status(str(snap.get("status") or "idle"), snap.get("last_error")))
    return snap
