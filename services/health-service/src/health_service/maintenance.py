"""`DELETE /api/database` (clean database) as an orchestration over the history owners (design 8). Validation and error texts are verbatim from the
monolith (app.py:464-486, store.clean_database). Owners (config `HS_OWNERS`, ordered): `legacy-core` (kind legacy: its own `DELETE /api/database`, until
cycle 16) and the native owners (kind purge: `POST /v1/admin/purge {confirmation, scope, before_ts}` with a mapping of their `deleted` keys to the legacy
keys). Not purged (legacy parity: `clean_database` leaves them): host samples, health events, notifications, catalog, PQ.

* scope `analysis`: forwarded to ts-analysis `DELETE /api/database` (it owns analyses and forwards legacy ids itself), status and body relayed;
* scope `stream`: source-registry `DELETE /v1/sources/{id}/history` (it already calls legacy or the probe and every history owner), relayed;
* scope `all`: refuse while analyses run (nothing deleted), then legacy-core, then every native owner with `before_ts` = the start of the request, so rows
  written after it survive a retry; an owner failure answers 502 naming it with the counts so far (purges are idempotent: retry is safe).
One clean at a time cluster-wide (advisory lock), every run audited in `maintenance_runs` BEFORE anything is deleted."""
from __future__ import annotations

import json
import time
from typing import Any, Callable
from urllib.parse import quote

from . import httpc
from .config import Config
from .log import log
from .store import PgStore

LEGACY_KEYS = ("analyses", "alarms", "scte35", "metrics", "pid_metrics", "srt_metrics")
RUNNING_TEXT = "wait for running analyses to finish before clearing the database"


def validate(data: Any) -> dict[str, Any]:
    """app.py:464-486, verbatim texts. Returns the normalised request; ValueError -> HTTP 400 {"error": text}."""
    if not isinstance(data, dict):
        raise ValueError("body must be a JSON object")
    if data.get("confirmation") != "DELETE":
        raise ValueError("type DELETE to confirm database cleanup")
    scope = data.get("scope")
    if scope not in {"all", "analysis", "stream"}:
        raise ValueError("scope must be all, analysis or stream")
    if scope == "stream":
        stream_id = data.get("stream_id")
        if not isinstance(stream_id, str) or not stream_id:
            raise ValueError("select an input")
    if scope == "analysis":
        analysis_id = data.get("analysis_id")
        if type(analysis_id) is not int or analysis_id < 1:
            raise ValueError("select a valid analysis record")
    return data


class Cleaner:
    def __init__(self, cfg: Config, store: PgStore, clock: Callable[[], float] = time.time, call: Callable[..., tuple[int, dict[str, str], bytes]] = httpc.request) -> None:
        self.cfg, self.store, self.clock, self.call = cfg, store, clock, call

    # ------------------------------------------------------------------ entry
    def clean(self, data: Any) -> tuple[int, dict[str, Any], int, list[dict[str, Any]]]:
        """-> (HTTP status, legacy-shaped body, run id, per-owner outcome). Raises ValueError (400), store.Busy (409), psycopg errors (503)."""
        req = validate(data)
        with self.store.maintenance() as m:
            run_id = m.start(req["scope"], {k: v for k, v in req.items() if k != "confirmation"})     # the audit row is the FIRST write
            owners: list[dict[str, Any]] = []
            try:
                status, body = self._execute(req, owners)
            except Exception as exc:                               # noqa: BLE001
                m.finish(run_id, 500, {"error": type(exc).__name__}, owners)
                raise
            m.finish(run_id, status, body, owners)
            log("clean.done", scope=req["scope"], status=status, run_id=run_id, owners=[(o["name"], o["status"]) for o in owners])
            return status, body, run_id, owners

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _json(payload: bytes) -> dict[str, Any]:
        try:
            doc = json.loads(payload or b"{}")
        except ValueError:
            return {}
        return doc if isinstance(doc, dict) else {}

    def _relay(self, name: str, status: int, payload: bytes, owners: list[dict[str, Any]]) -> tuple[int, dict[str, Any]]:
        body = self._json(payload)
        owners.append({"name": name, "status": status, "deleted": body.get("deleted") or {}})
        return status, body

    # ------------------------------------------------------------------ scopes
    def _execute(self, req: dict[str, Any], owners: list[dict[str, Any]]) -> tuple[int, dict[str, Any]]:
        scope = req["scope"]
        if scope == "analysis":
            return self._forward("ts-analysis", self.cfg.analysis_url, "DELETE", "/api/database", json.dumps(req).encode(), self.cfg.clean_owner_timeout_s, owners)
        if scope == "stream":
            path = f"/v1/sources/{quote(req['stream_id'], safe='')}/history" + ("?reset_counters=true" if req.get("reset_counters") else "")
            return self._forward("source-registry", self.cfg.registry_url, "DELETE", path, None, self.cfg.clean_legacy_timeout_s, owners)
        return self._all(owners)

    def _forward(self, name: str, base: str, method: str, path: str, body: bytes | None, timeout: float,
                 owners: list[dict[str, Any]]) -> tuple[int, dict[str, Any]]:
        try:
            status, _, payload = self.call(method, base, path, body, timeout)
        except httpc.Unavailable:
            owners.append({"name": name, "status": 0, "deleted": {}})
            return 502, {"error": f"{name} is unavailable; nothing was deleted"}
        return self._relay(name, status, payload, owners)

    def _running(self) -> int | None:
        try:
            status, _, payload = self.call("GET", self.cfg.analysis_url, "/v1/analyses/stats", None, 5.0)
        except httpc.Unavailable:
            return None
        doc = self._json(payload)
        return int(doc["running"]) if status == 200 and isinstance(doc.get("running"), int) else None

    def _all(self, owners: list[dict[str, Any]]) -> tuple[int, dict[str, Any]]:
        running = self._running()
        if running is None:
            return 502, {"error": "ts-analysis is unavailable; nothing was deleted"}
        if running:
            return 400, {"error": RUNNING_TEXT}
        started = self.clock()
        deleted = dict.fromkeys(LEGACY_KEYS, 0)
        warning: str | None = None
        for o in self.cfg.owners:
            name, base = o["name"], o["url"]
            if o["kind"] == "legacy":
                body = json.dumps({"confirmation": "DELETE", "scope": "all"}).encode()
                try:
                    status, _, payload = self.call("DELETE", base, "/api/database", body, self.cfg.clean_legacy_timeout_s)
                except httpc.Unavailable:
                    owners.append({"name": name, "status": 0, "deleted": {}})
                    return 502, {"error": f"{name} is unavailable; nothing was deleted"}
                answer = self._json(payload)
                owners.append({"name": name, "status": status, "deleted": answer.get("deleted") or {}})
                if status != 200:
                    return status, answer                          # legacy-core checks its own running analyses and answers 400 itself
                for key, count in (answer.get("deleted") or {}).items():
                    deleted[key] = deleted.get(key, 0) + int(count)
                warning = answer.get("warning") or warning
                continue
            body = json.dumps({"confirmation": "DELETE", "scope": "all", "before_ts": started}).encode()
            try:
                status, _, payload = self.call("POST", base, "/v1/admin/purge", body, self.cfg.clean_owner_timeout_s)
                answer = self._json(payload)
                counts = answer.get("deleted")
                if status == 409:
                    owners.append({"name": name, "status": status, "deleted": {}})
                    return 400, {"error": RUNNING_TEXT, "deleted": deleted}
                if status != 200 or not isinstance(counts, dict):
                    raise httpc.Unavailable(f"status {status}")
                mapped = {key: int(count) for key, count in counts.items()}
            except (httpc.Unavailable, ValueError, TypeError):
                log("clean.owner_failed", level="error", owner=name)
                owners.append({"name": name, "status": 0, "deleted": {}})
                return 502, {"error": f"{name} is unavailable; records were partly deleted, retry", "deleted": deleted}
            owners.append({"name": name, "status": status, "deleted": mapped})
            for key, count in mapped.items():
                target = (o.get("map") or {}).get(key)
                if target:
                    deleted[target] = deleted.get(target, 0) + count
        body_out: dict[str, Any] = {"deleted": deleted}
        if warning:
            body_out["warning"] = warning
        return 200, body_out
