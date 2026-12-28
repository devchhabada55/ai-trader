"""Multi-timeframe 5/10/15-minute technicals for the afternoon F&O plan."""

from __future__ import annotations

from datetime import datetime, time, timedelta
from typing import Any, Iterable

from trader.clock import IST, now_ist
from trader.data.candles import bar_start, is_bar_complete
from trader.strategy.setups import Bar, vwap

SESSION_OPEN = time(9, 15)


def completed_session_bars(bars: list[Bar], now: datetime | None = None) -> list[Bar]:
    kept: list[Bar] = []
    session_day = now_ist(now).date() if now is not None else None
    for bar in bars:
        local = bar_start(bar.ts)
        if local.time() < SESSION_OPEN or local.time() >= time(15, 30):
            continue
        if session_day is not None and local.date() != session_day:
            continue
        if now is not None and not is_bar_complete(bar.ts, now, 5):
            continue
        kept.append(bar)
    return kept


def resample(bars: list[Bar], minutes: int, now: datetime | None = None) -> list[Bar]:
    source = completed_session_bars(bars, now) if now is not None else list(bars)
    if minutes <= 5 or not source:
        return list(source)
    buckets: dict[datetime, list[Bar]] = {}
    for bar in source:
        buckets.setdefault(_bucket_start(bar.ts, minutes), []).append(bar)
    expected = max(minutes // 5, 1)
    out: list[Bar] = []
    clock = now_ist(now) if now is not None else None
    for start in sorted(buckets):
        chunk = sorted(buckets[start], key=lambda item: bar_start(item.ts))
        if clock is not None:
            if start + timedelta(minutes=minutes) > clock:
                continue
            have = {bar_start(item.ts) for item in chunk}
            needed = {start + timedelta(minutes=5 * i) for i in range(expected)}
            if not needed.issubset(have):
                continue
        out.append(
            Bar(
                ts=start,
                open=chunk[0].open,
                high=max(item.high for item in chunk),
                low=min(item.low for item in chunk),
                close=chunk[-1].close,
                volume=sum(item.volume for item in chunk),
            )
        )
    return out


def _bucket_start(ts: datetime, minutes: int) -> datetime:
    local = ts.astimezone(IST) if ts.tzinfo else ts.replace(tzinfo=IST)
    open_dt = datetime.combine(local.date(), SESSION_OPEN, tzinfo=local.tzinfo)
    elapsed = max(int((local - open_dt).total_seconds() // 60), 0)
    bucket = (elapsed // minutes) * minutes
    return open_dt + timedelta(minutes=bucket)


def sma(values: Iterable[float], length: int) -> float | None:
    series = list(values)
    if length <= 0 or len(series) < length:
        return None
    window = series[-length:]
    return sum(window) / length


def rsi(closes: list[float], length: int = 14) -> float | None:
    if len(closes) <= length:
        return None
    gains = 0.0
    losses = 0.0
    for prev, cur in zip(closes[-length - 1 : -1], closes[-length:]):
        delta = cur - prev
        if delta >= 0:
            gains += delta
        else:
            losses -= delta
    if losses == 0:
        return 100.0
    rs = (gains / length) / (losses / length)
    return 100.0 - (100.0 / (1.0 + rs))


def timeframe_view(
    bars: list[Bar],
    label: str,
    vwap_bars: list[Bar] | None = None,
    vwap_available: bool = True,
) -> dict[str, Any]:
    if len(bars) < 3:
        return {"timeframe": label, "ready": False, "trend": "range", "score": 0}
    closes = [bar.close for bar in bars]
    last = bars[-1]
    source = vwap_bars if vwap_bars is not None else bars
    level = vwap(source) if vwap_available and source else None
    vwap_price = source[-1].close if level is not None else None
    mean = sma(closes, min(8, len(closes)))
    momentum = rsi(closes, min(14, max(len(closes) - 1, 2)))
    rising = closes[-1] > closes[-2] > closes[-3]
    falling = closes[-1] < closes[-2] < closes[-3]
    higher_high = bars[-1].high >= max(bar.high for bar in bars[-4:-1])
    lower_low = bars[-1].low <= min(bar.low for bar in bars[-4:-1])
    score = 0
    if level is not None and vwap_price is not None:
        score += 1 if vwap_price >= level else -1
    if mean is not None:
        score += 1 if last.close >= mean else -1
    if rising:
        score += 1
    elif falling:
        score -= 1
    if higher_high:
        score += 1
    if lower_low:
        score -= 1
    if last.close > bars[0].open:
        score += 1
    elif last.close < bars[0].open:
        score -= 1
    if score >= 2:
        trend = "up"
    elif score <= -2:
        trend = "down"
    else:
        trend = "range"
    return {
        "timeframe": label,
        "ready": True,
        "trend": trend,
        "score": score,
        "last": round(last.close, 2),
        "vwap": None if level is None else round(level, 2),
        "vwap_price": None if vwap_price is None else round(vwap_price, 2),
        "vwap_available": level is not None,
        "sma": None if mean is None else round(mean, 2),
        "rsi": None if momentum is None else round(momentum, 1),
        "session_change_pct": round((last.close - bars[0].open) / bars[0].open * 100.0, 3) if bars[0].open else 0.0,
        "bars": len(bars),
    }


def analyse_chart(
    bars: list[Bar],
    vwap_bars: list[Bar] | None = None,
    vwap_available: bool = True,
    now: datetime | None = None,
) -> dict[str, Any]:
    bars = completed_session_bars(bars, now) if now is not None else list(bars)
    if vwap_bars is not None and now is not None:
        vwap_bars = completed_session_bars(vwap_bars, now)
    vwap_5 = vwap_bars
    vwap_10 = resample(vwap_bars, 10, now=now) if vwap_bars else None
    vwap_15 = resample(vwap_bars, 15, now=now) if vwap_bars else None
    views = {
        "5minute": timeframe_view(bars, "5minute", vwap_5, vwap_available),
        "10minute": timeframe_view(resample(bars, 10, now=now), "10minute", vwap_10, vwap_available),
        "15minute": timeframe_view(resample(bars, 15, now=now), "15minute", vwap_15, vwap_available),
    }
    scores = [int(view.get("score") or 0) for view in views.values() if view.get("ready")]
    trends = [str(view.get("trend")) for view in views.values() if view.get("ready")]
    if len(scores) < 2:
        bias = "range"
    elif all(trend == "up" for trend in trends) or (sum(scores) >= 6 and trends.count("up") >= 2):
        bias = "bullish"
    elif all(trend == "down" for trend in trends) or (sum(scores) <= -6 and trends.count("down") >= 2):
        bias = "bearish"
    else:
        bias = "range"
    prefer = {"bullish": "CE", "bearish": "PE"}.get(bias, "none")
    return {
        "bias": bias,
        "prefer": prefer,
        "confidence": 0.62 if prefer != "none" else 0.4,
        "timeframes": views,
        "source": "deterministic_mtf",
    }


def compact_bars(bars: list[Bar], limit: int = 24) -> list[dict[str, Any]]:
    rows = []
    for bar in bars[-limit:]:
        rows.append(
            {
                "ts": bar.ts.isoformat(),
                "o": round(bar.open, 2),
                "h": round(bar.high, 2),
                "l": round(bar.low, 2),
                "c": round(bar.close, 2),
                "v": round(bar.volume, 0),
            }
        )
    return rows
