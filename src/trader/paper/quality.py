"""Quality gate: 5 trades is a cap, not a quota. Skip weak setups."""

from __future__ import annotations

from trader.agents.analysts import DevilsAdvocate, TechnicalAnalyst
from trader.config import get_settings
from trader.schemas.proposal import TradeProposal
from trader.strategy.setups import Bar


def reward_risk(proposal: TradeProposal) -> float:
    risk = abs(proposal.entry_price - proposal.stop_loss)
    reward = abs(proposal.target - proposal.entry_price)
    if risk <= 0:
        return 0.0
    return reward / risk


def news_blocks(proposal: TradeProposal, report: dict) -> str | None:
    for card in report.get("event_cards") or []:
        instruments = card.get("instruments") or []
        headline = (card.get("headline") or "").upper()
        symbol = proposal.instrument.split(":")[-1]
        mentions = symbol in headline or proposal.instrument in instruments or symbol in instruments
        if not mentions or card.get("materiality") != "material":
            continue
        direction = card.get("direction")
        if proposal.side == "BUY" and direction == "bearish":
            return f"material bearish news: {card.get('headline')}"
        if proposal.side == "SELL" and direction == "bullish":
            return f"material bullish news: {card.get('headline')}"
        if card.get("priced_in"):
            return "event already priced in"
    return None


def evaluate_quality(
    proposal: TradeProposal,
    report: dict | None,
    bars: list[Bar],
    first_trade: bool,
) -> tuple[bool, list[str], dict]:
    settings = get_settings()
    reasons: list[str] = []
    packet: dict = {"reward_risk": round(reward_risk(proposal), 2), "first_trade": first_trade}

    if not report:
        return False, ["no research report for today; first trade waits for research"], packet

    watch = {
        item.get("instrument")
        for item in (report.get("watchlist") or {}).get("items") or []
        if not item.get("excluded")
    }
    nifty_option_ok = (
        proposal.book == "index_option"
        and proposal.instrument.startswith("NFO:NIFTY")
        and not proposal.instrument.startswith("NFO:NIFTYNXT")
        and ("NSE:NIFTY 50" in watch or proposal.instrument in watch)
    )
    bank_option_ok = (
        proposal.book == "index_option"
        and proposal.instrument.startswith("NFO:BANKNIFTY")
        and (proposal.instrument.endswith("CE") or proposal.instrument.endswith("PE"))
        and ("NSE:NIFTY BANK" in watch or proposal.instrument in watch)
    )
    option_ok = nifty_option_ok or bank_option_ok
    if proposal.instrument not in watch and not option_ok:
        reasons.append("instrument not on researched watchlist")

    rr = reward_risk(proposal)
    min_rr = settings.paper.first_trade_min_rr if first_trade else settings.paper.later_trade_min_rr
    min_conf = (
        settings.paper.first_trade_min_confidence
        if first_trade
        else settings.paper.later_trade_min_confidence
    )
    if rr < min_rr:
        reasons.append(f"reward/risk {rr:.2f} below {min_rr}")
    if proposal.confidence < min_conf:
        reasons.append(f"confidence {proposal.confidence} below {min_conf}")

    blocked = news_blocks(proposal, report)
    if blocked:
        reasons.append(blocked)

    view = None
    if bars:
        view = TechnicalAnalyst().view(proposal.instrument, bars)
        packet["technical"] = view.model_dump()
        if first_trade:
            if proposal.book == "index_option" and proposal.instrument.endswith("PE"):
                if proposal.side == "BUY" and view.trend == "up":
                    reasons.append("first trade rejected: underlying trend is up")
            else:
                if proposal.side == "BUY" and view.trend == "down":
                    reasons.append("first trade rejected: technical trend is down")
                if proposal.side == "SELL" and view.trend == "up":
                    reasons.append("first trade rejected: technical trend is up")

    objections = DevilsAdvocate().objections(proposal.thesis, proposal.evidence)
    packet["objections"] = objections
    packet["regime"] = (report.get("regime") or {}).get("regime")
    packet["sources"] = report.get("sources") or []
    if first_trade and any("already" in o.lower() or "priced" in o.lower() for o in objections):
        reasons.append("devil's advocate: move may already be priced in")

    packet["accepted"] = not reasons
    packet["reasons"] = reasons
    return (not reasons), reasons, packet
