"""Order rate limiter: stay far below 10/s, 400/min, 5000/day."""

from __future__ import annotations

import time
from collections import deque


class OrderRateLimiter:
    def __init__(self, per_second: int = 5, per_minute: int = 60, per_day: int = 400) -> None:
        self.per_second = per_second
        self.per_minute = per_minute
        self.per_day = per_day
        self.events: deque[float] = deque()

    def allow(self, now: float | None = None) -> bool:
        ts = now if now is not None else time.time()
        while self.events and ts - self.events[0] > 86400:
            self.events.popleft()
        last_second = sum(1 for t in self.events if ts - t < 1)
        last_minute = sum(1 for t in self.events if ts - t < 60)
        if last_second >= self.per_second or last_minute >= self.per_minute or len(self.events) >= self.per_day:
            return False
        self.events.append(ts)
        return True
