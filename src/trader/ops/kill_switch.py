from __future__ import annotations

from trader.db import audit, kv_get, kv_set


class KillSwitch:
    def __init__(self) -> None:
        self._active_cache: bool | None = None

    def active(self) -> bool:
        value = bool(kv_get("kill_switch", False))
        self._active_cache = value
        return value

    def cached_active(self) -> bool:
        return bool(self._active_cache)

    def engage(self, reason: str = "manual") -> None:
        kv_set("kill_switch", True)
        kv_set("safe_mode", True)
        self._active_cache = True
        audit("kill_switch", {"active": True, "reason": reason})

    def release(self) -> None:
        kv_set("kill_switch", False)
        self._active_cache = False
        audit("kill_switch", {"active": False})

    def safe_mode(self) -> bool:
        return bool(kv_get("safe_mode", False)) or self.active()

    def enter_safe_mode(self, reason: str) -> None:
        kv_set("safe_mode", True)
        audit("safe_mode", {"reason": reason})
