"""The explicit, persisted rule state of one node (design 4.2): everything `HealthSampler` kept in attributes (`pending`, `emitted`, `active`, `streak`,
`counters`, `nic`) plus `extra` for the additive rules. JSON round trip is exact (`nic` tuples come back as tuples)."""
from __future__ import annotations

from typing import Any

from . import rules_clock


class State:
    def __init__(self) -> None:
        self.pending: dict[str, int] = {}
        self.emitted: dict[str, float] = {}
        self.active: dict[str, bool] = {}
        self.streak: dict[str, int] = {}
        self.counters: dict[str, int] = {}
        self.nic: dict[str, tuple[int, int]] = {}
        self.extra: dict[str, Any] = {}
        # transient, never persisted
        self.now_counters: dict[str, int] = {}
        self.out: list[tuple[float, str, str, str, str]] = []

    def _event(self, severity: str, source: str, code: str, message: str) -> None:
        """What `HealthSampler._event` did with the store: here the event is queued with the sample clock; the engine commits it."""
        self.out.append((rules_clock.time(), severity, source, code, message))

    def to_json(self) -> dict[str, Any]:
        return {"pending": dict(self.pending), "emitted": dict(self.emitted), "active": dict(self.active), "streak": dict(self.streak),
                "counters": dict(self.counters), "nic": {k: list(v) for k, v in self.nic.items()}, "extra": self.extra}

    @classmethod
    def from_json(cls, data: dict[str, Any] | None) -> "State":
        st = cls()
        if not data:
            return st
        st.pending = {str(k): int(v) for k, v in (data.get("pending") or {}).items()}
        st.emitted = {str(k): float(v) for k, v in (data.get("emitted") or {}).items()}
        st.active = {str(k): bool(v) for k, v in (data.get("active") or {}).items()}
        st.streak = {str(k): int(v) for k, v in (data.get("streak") or {}).items()}
        st.counters = {str(k): int(v) for k, v in (data.get("counters") or {}).items()}
        st.nic = {str(k): (int(v[0]), int(v[1])) for k, v in (data.get("nic") or {}).items()}
        st.extra = dict(data.get("extra") or {})
        return st
