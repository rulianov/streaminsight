"""Tells metrics-service that an input was deleted, so a later input with the same id does not inherit its measurements
(history bar, share page, "learn normal", episode counts). Best effort: a deletion never fails because of it."""
from __future__ import annotations

import json

from .log import log

TIMEOUT_S = 3.0


def tell(url: str, source_id: str) -> None:
    if not url:
        return
    from .mirror import LegacyClient

    try:
        status, _, _ = LegacyClient(url).request("POST", "/v1/admin/removed", json.dumps({"source_id": source_id}).encode(),
                                                 "application/json", read_timeout=TIMEOUT_S)
        if status != 200:
            raise OSError(f"HTTP {status}")
    except Exception as exc:  # noqa: BLE001
        log("removed.not_recorded", level="warning", source=source_id, error=str(exc)[:200])
