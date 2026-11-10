"""ProbeRollout pacing (design 2, plan 5.5): image changes are granted a slot while fewer than `maxUnavailablePercent` of the sources are
mid-replacement; a canary selector goes first; `paused` grants nothing. A spec edit is never paced here (it replaces at once)."""
from __future__ import annotations

import math
import threading
from typing import Any, Mapping


class RolloutGate:
    def __init__(self, max_percent: float = 5.0) -> None:
        self.max_percent = max_percent
        self.granted: set[str] = set()
        self.peak = 0                                    # most slots held at once since the process started (cycle 14 G7: never more than 5 % mid-replacement)
        self._lock = threading.Lock()

    @staticmethod
    def selects(selector: Mapping[str, Any] | None, cr: Mapping[str, Any]) -> bool:
        labels = (cr["metadata"].get("labels") or {})
        return bool(selector) and all(labels.get(k) == v for k, v in ((selector or {}).get("matchLabels") or {}).items())

    def limit(self, total: int) -> int:
        return max(1, math.ceil(total * self.max_percent / 100.0))

    def request(self, cr_name: str, total: int, rollout: Mapping[str, Any] | None, is_canary: bool, canaries_pending: int) -> tuple[bool, str]:
        """(granted, reason). Idempotent: a CR that already holds a slot keeps it until `release`."""
        spec = (rollout or {}).get("spec") or {}
        with self._lock:
            if cr_name in self.granted:
                return True, ""
            if spec.get("paused"):
                return False, "rollout paused"
            if spec.get("canarySelector") and canaries_pending > 0 and not is_canary:
                return False, "waiting for the canary sources"
            if len(self.granted) >= self.limit(total):
                return False, f"rollout slot busy ({len(self.granted)} of {self.limit(total)})"
            self.granted.add(cr_name)
            self.peak = max(self.peak, len(self.granted))
            return True, ""

    def release(self, cr_name: str) -> None:
        with self._lock:
            self.granted.discard(cr_name)

    def in_flight(self) -> int:
        return len(self.granted)
