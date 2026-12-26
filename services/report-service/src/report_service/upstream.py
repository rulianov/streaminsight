"""Reads from the data owners (design 5.2; plan rule 4.4: additive, tolerant readers, N-1). Every call is cluster-internal HTTP/JSON.

* metrics-service  GET /v1/reports/states | aggregates | sources | status   (report_intervals / report_15m + the live tail)
* alarm-service    GET /v1/alarms/counts?reasons=1                           (alarm counts per 15 min, input-state alarms for outage reasons)
* scte35-service   GET /v1/scte35/counts                                      (SCTE-35 counts per 15 min)
* health-service   GET /v1/health/coverage                                    (events, host CPU/memory)
* source-registry  GET /v1/sources                                            (names, enabled, URL, expected bitrate)
* notification-service GET /v1/notifications/settings, POST /v1/notifications/deliver

An owner that answers 404 for the new endpoint (an older release) or cannot be reached makes the section empty with a data note
("... not available from alarm-service: ..."), never a failed report: `Missing` carries the note.
Requests for many sources are paged (`page_size`, 500) and run in parallel (`parallel`, 4).
"""
from __future__ import annotations

import base64
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

from .log import log


class Missing(Exception):
    """The owner cannot give this data (old release, down): the text becomes a data note."""


class Http:
    def __init__(self, base: str, name: str, timeout: float = 60.0) -> None:
        self.base, self.name, self.timeout = base.rstrip("/"), name, timeout

    def call(self, method: str, path: str, query: dict[str, Any] | None = None, body: Any = None, timeout: float | None = None) -> Any:
        if not self.base:
            raise Missing(f"{self.name} is not configured")
        url = self.base + path + ("?" + urllib.parse.urlencode(query) if query else "")
        data = json.dumps(body, separators=(",", ":")).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={"Accept": "application/json", **(
            {"Content-Type": "application/json"} if data is not None else {})})
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                return json.loads(resp.read() or b"null")
        except urllib.error.HTTPError as exc:
            text = exc.read()[:300].decode("utf-8", "replace")
            if exc.code in (404, 405, 501):
                raise Missing(f"not available from {self.name} (HTTP {exc.code}: an older release without this endpoint)") from None
            try:
                text = json.loads(text).get("error") or text
            except (ValueError, AttributeError):
                pass
            raise Missing(f"{self.name} answered HTTP {exc.code}: {text}") from None
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise Missing(f"{self.name} is unavailable ({type(exc).__name__}: {str(exc)[:120]})") from None

    def get(self, path: str, **query: Any) -> Any:
        return self.call("GET", path, {k: v for k, v in query.items() if v is not None})


def pages(items: list[str], size: int) -> list[list[str]]:
    return [items[i:i + size] for i in range(0, len(items), size)] or [[]]


class Upstreams:
    def __init__(self, cfg: Any) -> None:
        t = cfg.upstream_timeout_s
        self.cfg = cfg
        self.metrics = Http(cfg.metrics_url, "metrics-service", t)
        self.alarms = Http(cfg.alarms_url, "alarm-service", t)
        self.scte35 = Http(cfg.scte35_url, "scte35-service", t)
        self.health = Http(cfg.health_url, "health-service", t)
        self.notify = Http(cfg.notify_url, "notification-service", t)
        self.sources = Http(cfg.sources_url, "source-registry", t)
        self.pool = ThreadPoolExecutor(max_workers=cfg.parallel, thread_name_prefix="upstream")
        self._cache: dict[str, tuple[float, Any]] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ cached small reads
    def _cached(self, key: str, ttl: float, fn: Callable[[], Any]) -> Any:
        now = time.monotonic()
        with self._lock:
            hit = self._cache.get(key)
            if hit and now - hit[0] < ttl:
                return hit[1]
        value = fn()
        with self._lock:
            self._cache[key] = (now, value)
        return value

    def configured(self) -> list[dict[str, Any]]:
        """source-registry's sources as the monolith's config.json `streams` (id, name, url, enabled, expected_bitrate_bps)."""
        def fetch() -> list[dict[str, Any]]:
            doc = self.sources.get("/v1/sources")
            return [s for s in (doc or {}).get("sources") or [] if isinstance(s, dict) and s.get("id")]
        return self._cached("sources", 10.0, fetch)

    def notify_context(self) -> dict[str, Any]:
        return self._cached("notify", self.cfg.settings_cache_s, lambda: self.notify.get("/v1/notifications/settings") or {})

    # ------------------------------------------------------------------ paged, parallel reads
    def _paged(self, fn: Callable[[list[str] | None], Any], sources: list[str] | None) -> list[Any]:
        if sources is None:
            return [fn(None)]
        return list(self.pool.map(fn, pages(sorted(sources), self.cfg.page_size)))

    def metric_sources(self) -> list[str]:
        return list((self.metrics.get("/v1/reports/sources") or {}).get("sources") or [])

    def states(self, sources: list[str], start: float, end: float) -> dict[str, Any]:
        """Intervals per source (stored + live tail) and the coverage of the first page. `ses` (method 2 pieces) is None when
        metrics-service does not send them (2.1.0)."""
        def one(page: list[str] | None) -> dict[str, Any]:
            if page == []:
                return {"intervals": {}, "coverage": {}}
            return self.metrics.get("/v1/reports/states", sources=",".join(page or []) or None, **{"from": repr(start), "to": repr(end)})
        out: dict[str, Any] = {"intervals": {}, "coverage": {}, "last_sample": {}, "ses": {}}
        for doc in self._paged(one, sources):
            if "ses" not in doc and doc.get("intervals"):
                out["ses"] = None
            elif out["ses"] is not None:
                out["ses"].update(doc.get("ses") or {})
            out["intervals"].update(doc.get("intervals") or {})
            out["last_sample"].update(doc.get("last_sample") or {})
            cov = doc.get("coverage") or {}
            if not out["coverage"]:
                out["coverage"] = dict(cov)
            elif cov.get("tail_from") is not None:
                tf = out["coverage"].get("tail_from")
                out["coverage"]["tail_from"] = cov["tail_from"] if tf is None else min(tf, cov["tail_from"])
        return out

    def aggregates(self, sources: list[str], start: float, end: float) -> list[dict[str, Any]]:
        def one(page: list[str] | None) -> list[dict[str, Any]]:
            if page == []:
                return []
            return (self.metrics.get("/v1/reports/aggregates", sources=",".join(page or []) or None,
                                     **{"from": repr(start), "to": repr(end)}) or {}).get("buckets") or []
        return [row for rows in self._paged(one, sources) for row in rows]

    def alarm_counts(self, sources: list[str] | None, b0: float, b1: float, reasons_from: float, reasons_to: float
                     ) -> tuple[list[tuple], list[list[Any]]]:
        def one(page: list[str] | None) -> tuple[list, list]:
            if page == []:
                return [], []
            q = {"sources": ",".join(page) if page else None, "from": repr(b0), "to": repr(b1)}
            rows = (self.alarms.get("/v1/alarms/counts", **q) or {}).get("rows") or []
            q.update({"from": repr(reasons_from), "to": repr(reasons_to), "reasons": "1"})
            reasons = (self.alarms.get("/v1/alarms/counts", **q) or {}).get("reasons") or []
            return rows, reasons
        codes, reasons = [], []
        for rows, rs in self._paged(one, sources):
            codes += [(r[0], int(r[1]), "alarm", r[2], int(r[3]), int(r[4])) for r in rows]
            reasons += rs
        return codes, reasons

    def scte35_counts(self, sources: list[str] | None, b0: float, b1: float) -> list[tuple]:
        def one(page: list[str] | None) -> list:
            if page == []:
                return []
            return (self.scte35.get("/v1/scte35/counts", sources=",".join(page) if page else None,
                                    **{"from": repr(b0), "to": repr(b1)}) or {}).get("rows") or []
        return [(r[0], int(r[1]), "scte35", r[2], 0, int(r[3])) for rows in self._paged(one, sources) for r in rows]

    def coverage(self, start: float, end: float) -> dict[str, Any]:
        return self.health.get("/v1/health/coverage", **{"from": repr(start), "to": repr(end)}) or {}

    # ------------------------------------------------------------------ delivery
    def deliver(self, destination: str, payload: dict[str, Any], to: str = "") -> dict[str, Any]:
        """One destination, the monolith `Notifier.send_report` result shape ({ok, detail|error})."""
        body = {"destinations": [destination], "subject": payload.get("subject") or "", "text": payload.get("text") or "",
                "html": payload.get("html") or "", "instance": payload.get("instance") or "",
                "attachments": [{"filename": f, "mime": m, "data": base64.b64encode(bytes(b)).decode()} for f, m, b in payload.get("attachments") or []]}
        if to:
            body["to"] = to
        try:
            doc = self.notify.call("POST", "/v1/notifications/deliver", body=body, timeout=self.cfg.deliver_timeout_s)
        except Missing as exc:
            log("deliver.failed", level="warning", destination=destination, error=str(exc)[:200])
            return {"ok": False, "error": str(exc)}
        result = ((doc or {}).get("results") or [{}])[0]
        return {k: v for k, v in result.items() if k != "destination"} or {"ok": False, "error": "no answer from notification-service"}
