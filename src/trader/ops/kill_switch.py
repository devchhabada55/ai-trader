from __future__ import annotations

from trader.db import audit, kv_get, kv_set


class KillSwitch:
    def active(self) -> bool:
        return bool(kv_get("kill_switch", False))

    def engage(self, reason: str = "manual") -> None:
        kv_set("kill_switch", True)
        kv_set("safe_mode", True)
        audit("kill_switch", {"active": True, "reason": reason})

    def release(self) -> None:
        kv_set("kill_switch", False)
        audit("kill_switch", {"active": False})

    def safe_mode(self) -> bool:
        return bool(kv_get("safe_mode", False)) or self.active()

    def enter_safe_mode(self, reason: str) -> None:
        kv_set("safe_mode", True)
        audit("safe_mode", {"reason": reason})
