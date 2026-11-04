"""History delete fan-out, `DELETE /v1/sources/{id}/history` (design 1.3, 3.3).

1. unknown id                   -> 400 {"error": "unknown input"} (legacy text)
2. engine=legacy                -> legacy-core's own `DELETE /api/database {scope: stream}` (relayed 400s; unreachable -> 502, NO owner called)
3. every REG_HISTORY_OWNERS     -> POST <url>/v1/admin/purge {scope: stream, stream_id, confirmation: DELETE}  (native rows only)
4. engine=probe                 -> probe-gateway verb clear_history; reset_counters is a probe-pod restart (cycle 13): 501 until then
5. answer in legacy's shape; counts are legacy's plus the owners' for the same table
"""
from __future__ import annotations

import json
from typing import Any

from .config import Config
from .crmap import engine_of
from .informer import SourceCache
from .log import log
from .mirror import LegacyClient, LegacyUnavailable

TABLES = ("metrics", "pid_metrics", "alarms", "scte35", "srt_metrics")
OWNER_TIMEOUT_S = 10.0


def clear_history(cfg: Config, cache: SourceCache, legacy: LegacyClient, source_id: str, reset_counters: bool,
                  owner_client: Any = None) -> tuple[int, dict[str, Any]]:
    obj = cache.by_source_id(source_id)
    if obj is None:
        return 400, {"error": "unknown input"}
    deleted = dict.fromkeys(TABLES, 0)
    counters_reset = False
    engine = engine_of(obj)
    if engine == "legacy":
        body = json.dumps({"confirmation": "DELETE", "scope": "stream", "stream_id": source_id,
                           "reset_counters": reset_counters}).encode()
        try:
            status, _, payload = legacy.request("DELETE", "/api/database", body, "application/json", read_timeout=120.0,
                                                accept_5xx=False)
        except LegacyUnavailable:
            return 502, {"error": "legacy-core is unavailable; nothing was deleted"}
        try:
            answer = json.loads(payload)
        except ValueError:
            return 502, {"error": "legacy-core is unavailable; nothing was deleted"}
        if status != 200:
            return status, answer
        for table, count in (answer.get("deleted") or {}).items():
            deleted[table] = deleted.get(table, 0) + int(count)
        counters_reset = bool(answer.get("counters_reset"))
    else:
        if reset_counters:
            return 501, {"error": "restarting a probe input is not available yet"}
        try:
            client = owner_client or LegacyClient(cfg.probe_gateway_url)
            status, _, payload = client.request("POST", f"/v1/probe/{source_id}/clear_history", b"{}", "application/json",
                                                read_timeout=OWNER_TIMEOUT_S, accept_5xx=True)
            answer = json.loads(payload or b"{}")
            if status != 200:
                return 502, {"error": "probe-gateway could not clear the history; nothing else was deleted", "deleted": deleted}
            for table, count in (answer.get("deleted") or {}).items():
                deleted[table] = deleted.get(table, 0) + int(count)
        except (LegacyUnavailable, ValueError):
            return 502, {"error": "probe-gateway is unavailable; nothing was deleted"}
    for name, url in cfg.history_owners:
        try:
            owner = LegacyClient(url)
            status, _, payload = owner.request(
                "POST", "/v1/admin/purge",
                json.dumps({"scope": "stream", "stream_id": source_id, "confirmation": "DELETE"}).encode(), "application/json",
                read_timeout=OWNER_TIMEOUT_S)
            if status != 200:
                raise LegacyUnavailable(f"status {status}")
            for table, count in (json.loads(payload).get("deleted") or {}).items():
                deleted[table] = deleted.get(table, 0) + int(count)
        except (LegacyUnavailable, ValueError) as exc:
            log("fanout.owner_failed", level="warning", owner=name, error=type(exc).__name__)
            return 502, {"error": f"{name} is unavailable; history was partly deleted, retry", "deleted": deleted}
    return 200, {"deleted": deleted, "counters_reset": counters_reset}
