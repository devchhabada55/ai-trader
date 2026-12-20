"""Walk-forward splits. A setup with non-positive out-of-sample expectancy is disabled."""

from __future__ import annotations

from trader.backtest.engine import BacktestEngine, BacktestResult
from trader.strategy.setups import Bar


def walk_forward(
    instrument: str,
    days: list[list[Bar]],
    train_days: int = 10,
    test_days: int = 5,
) -> dict:
    engine = BacktestEngine()
    folds = []
    i = 0
    oos_pnl = 0.0
    oos_trades = 0
    while i + train_days + test_days <= len(days):
        train = days[i : i + train_days]
        test = days[i + train_days : i + train_days + test_days]
        train_pnl = sum(engine.run_day(instrument, d).net_pnl for d in train)
        test_results = [engine.run_day(instrument, d) for d in test]
        test_pnl = sum(r.net_pnl for r in test_results)
        test_n = sum(len(r.trades) for r in test_results)
        folds.append(
            {
                "train_pnl": train_pnl,
                "test_pnl": test_pnl,
                "test_trades": test_n,
            }
        )
        oos_pnl += test_pnl
        oos_trades += test_n
        i += test_days
    expectancy = (oos_pnl / oos_trades) if oos_trades else 0.0
    enabled = oos_trades >= 5 and expectancy > 0
    return {
        "folds": folds,
        "oos_pnl": oos_pnl,
        "oos_trades": oos_trades,
        "oos_expectancy": expectancy,
        "setups_enabled": enabled,
        "reason": "stable positive OOS expectancy" if enabled else "no edge or insufficient OOS trades",
    }


def combine(results: list[BacktestResult]) -> dict:
    trades = [t for r in results for t in r.trades]
    pnl = sum(t.pnl for t in trades)
    return {
        "trades": len(trades),
        "net_pnl": pnl,
        "expectancy": (pnl / len(trades)) if trades else 0.0,
    }
