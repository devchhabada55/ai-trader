from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from trader.ops.pipeline import TradingPipeline
from trader.schemas.proposal import TradeProposal
from trader.strategy.regime import classify_regime

IST = ZoneInfo("Asia/Kolkata")


def test_l1_pipeline_paper_fills(tmp_db):
    pipe = TradingPipeline(tmp_db)
    now = datetime(2026, 12, 21, 10, 0, tzinfo=IST)
    proposal = TradeProposal(
        instrument="NSE:INFY",
        book="cash_mis",
        side="BUY",
        entry_price=1500,
        stop_loss=1490,
        target=1520,
        thesis="ORB long",
        evidence=["bars", "setup"],
        invalidation="lose OR high",
        confidence=0.55,
        setup="opening_range_breakout",
        created_at=now,
        expires_at=now + timedelta(seconds=60),
    )
    regime = classify_regime("2026-12-21", 0.8)
    result = pipe.handle_proposal(proposal, regime, last_price=1500, now=now)
    assert result["status"] == "paper_filled"
    assert pipe.paper.positions()
    pipe.flatten("test")
    assert pipe.paper.positions() == []
