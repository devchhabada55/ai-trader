"""Telegram approvals. Only the whitelisted chat ID is accepted."""

from __future__ import annotations

import logging

from trader.config import get_settings
from trader.ops.kill_switch import KillSwitch
from trader.ops.pipeline import TradingPipeline
from trader.paper.session import PaperSession

log = logging.getLogger(__name__)


def chat_allowed(chat_id: str | int) -> bool:
    expected = str(get_settings().env.telegram_chat_id).strip()
    return bool(expected) and str(chat_id) == expected


def route_telegram_kill(paper_session: PaperSession, reason: str = "telegram kill") -> dict:
    """Central Telegram kill path: engage the switch and flatten through the paper session."""
    KillSwitch().engage("telegram")
    return paper_session.emergency_flatten(reason)


async def start_bot(pipeline: TradingPipeline, paper_session: PaperSession | None = None) -> None:
    token = get_settings().env.telegram_bot_token
    if not token:
        log.info("Telegram bot token not set; approvals stay on the dashboard")
        return
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
    from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

    kill = KillSwitch()
    session = paper_session or getattr(pipeline, "paper_session", None)

    async def guard(update: Update) -> bool:
        chat = update.effective_chat
        if not chat or not chat_allowed(chat.id):
            if update.effective_message:
                await update.effective_message.reply_text("Unauthorized chat.")
            return False
        return True

    async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await guard(update):
            return
        await update.message.reply_text(
            f"Kill switch: {kill.active()} | pending: {len(pipeline.pending)}"
        )

    async def cmd_kill(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await guard(update):
            return
        if session is None:
            kill.engage("telegram")
            await update.message.reply_text(
                "Kill switch engaged, but paper-session flatten is unavailable. Positions were not closed."
            )
            return
        snap = route_telegram_kill(session, "telegram kill")
        open_count = len(snap.get("open_positions") or [])
        if open_count:
            await update.message.reply_text(
                f"Kill switch engaged. Flatten incomplete: {open_count} position(s) still open because no valid exit quote was available."
            )
            return
        await update.message.reply_text("Kill switch engaged. Working orders cancelled, positions flattened.")

    async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if not query or not query.message or not chat_allowed(query.message.chat.id):
            return
        await query.answer()
        action, proposal_id = (query.data or "").split(":", 1)
        if action == "approve":
            result = pipeline.approve(proposal_id)
        else:
            result = pipeline.reject(proposal_id)
        await query.edit_message_text(str(result))

    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("kill", cmd_kill))
    app.add_handler(CallbackQueryHandler(on_button))
    await app.initialize()
    await app.start()
    log.info("Telegram bot started")


def approval_keyboard(proposal_id: str):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Approve", callback_data=f"approve:{proposal_id}"),
                InlineKeyboardButton("Reject", callback_data=f"reject:{proposal_id}"),
            ]
        ]
    )
