"""The monolith's `streamscope.reporting.api.ReportService` on cluster data (cycle 22 W5).

Everything that makes a report the same as in the monolith is REUSED unchanged from the baseline package: validation and normalisation
of definitions, sets and maintenance windows, run / export / send-now flows, the schedule computation (`schedule.due_runs`), `compute`
(report JSON), `output` and `render` (HTML, PDF, CSV, XLSX, email summary) and the `/api/reports/*` dispatch (`handle`). This subclass
replaces only what touches the monolith's process: its SQLite store (-> `PgReportStore`), its rollup thread (-> metrics-service, read
through `load`), its notifier (-> notification-service `/deliver`), its config (-> source-registry) and its zone (-> notification-service
`timezone.effective`).

`load()` builds the monolith's `data` document from the owners:
* intervals: metrics-service states for [start - 1 day, end) (the extra day gives an outage already running at the start its true
  start for the reason), outage reasons from alarm-service's input-state alarms with the monolith rule (`rollup.compute_window`: an
  INPUT_FAILED within 15 s of the start, else the first of INPUT_FAILED / INPUT_RECONNECT / RECEIVER_RESTART, else "no packets"),
  unknown time inside disabled/removed spans of the source history dropped, and for a source neither configured nor in the history
  the unknown time after its last sample (metrics-service does not know "enabled"; the monolith writes no trailing unknown for an input
  that is not enabled), then clipped to the period;
* 15-minute rows: metrics-service aggregates; codes: alarm-service and scte35-service counts (tr101290 exact counts: phase 2);
* events and host statistics: health-service coverage.

Availability method 2 (2.2.0) also reads the states with `ses.MARGIN_S` around the period and their `ses` pieces; from a
metrics-service that does not send pieces (2.1.0) only signal loss is known, and the report says so.
"""
from __future__ import annotations

import queue
import secrets
import threading
import time
from pathlib import Path
from typing import Any

from streamscope.reporting import compute as cp
from streamscope.reporting import onepage, output, periods, ses
from streamscope.reporting import render as r
from streamscope.reporting.api import DEFAULT_OPTIONS, FORMATS, LIMITS, MAX_ACTIVE_WINDOWS, ReportService
from streamscope.reporting.state import BUCKET_S, NO_SIGNAL, UNKNOWN, bucket_of, merge_touching

from .log import log
from .upstream import Missing, Upstreams

REASON_LOOKBACK_S = 86400.0
REASON_CODES = {"INPUT_FAILED": "input failed", "INPUT_RECONNECT": "SRT/RIST reconnecting", "RECEIVER_RESTART": "receiver restarted"}


def _spans_disabled(history: list[dict[str, Any]], start: float, end: float) -> list[tuple[float, float]]:
    return cp.disabled_spans(history, start, end)


def assign_reasons(intervals: list[list[Any]], alarms: list[list[Any]]) -> None:
    """`rollup.compute_window`'s reason rule on every no-signal interval (alarms: [ts, source, code, message] of one source, by ts)."""
    for iv in intervals:
        if iv[2] != NO_SIGNAL:
            continue
        near = [a for a in alarms if iv[0] - 15 <= a[0] <= iv[0] + 15]
        failed = next((a for a in near if a[2] == "INPUT_FAILED"), None)
        pick = failed or (near[0] if near else None)
        if pick is None:
            iv[3] = "no packets"
        elif pick[2] == "INPUT_FAILED":
            iv[3] = f"input failed: {str(pick[3])[:80]}"
        else:
            iv[3] = REASON_CODES[pick[2]]


class NotifierClient:
    """The two methods of the monolith's Notifier that ReportService uses, through notification-service."""

    def __init__(self, up: Upstreams) -> None:
        self.up = up

    def email_destinations(self) -> list[dict[str, Any]]:
        try:
            return list(self.up.notify_context().get("email_destinations") or [])
        except Missing as exc:
            log("notify.settings_unavailable", level="warning", error=str(exc)[:200])
            return []

    def send_report(self, channel_id: str, payload: dict[str, Any], to: str = "") -> dict[str, Any]:
        return self.up.deliver(channel_id, payload, to)


class ClusterManager:
    """What ReportService reads from `MonitorManager`."""

    def __init__(self, cfg: Any, up: Upstreams) -> None:
        self.cfg, self.up = cfg, up
        self.lock = threading.Lock()
        self.notifier = NotifierClient(up)
        self.settings: dict[str, Any] = {"streams": []}

    def streams(self) -> list[dict[str, Any]]:
        return [{"id": s["id"], "status": "running" if s.get("enabled", True) else "disabled"} for s in self.settings.get("streams") or []]


class ClusterReportService(ReportService):
    def __init__(self, cfg: Any, store: Any, up: Upstreams | None = None, clock: Any = time.time) -> None:      # noqa: D107 - no super().__init__
        self.cfg, self.clock = cfg, clock
        self.up = up or Upstreams(cfg)
        self.manager = ClusterManager(cfg, self.up)
        self.store = store
        self.rs = store
        self.dir = Path(cfg.files_dir)
        self.rollup = None                                         # metrics-service owns the aggregates
        self.jobs: queue.Queue = queue.Queue()
        self.worker = threading.Thread(target=self._work, name="report-export", daemon=True)
        self.stop_event = threading.Event()
        self.run_slots = threading.BoundedSemaphore(cfg.render_slots)
        self.results: dict[str, dict[str, Any]] = {}
        self.notes: threading.local = threading.local()

    # ------------------------------------------------------------------ lifecycle (the scheduler runs in the lease holder: run.py)
    def start(self) -> None:
        self.worker.start()

    def stop(self) -> None:
        self.stop_event.set()
        self.jobs.put(None)

    # ------------------------------------------------------------------ context
    def _configured(self) -> list[dict[str, Any]]:
        try:
            streams = self.up.configured()
        except Missing as exc:
            self._note(f"Input names and states are {str(exc)}; inputs are listed by id.")
            streams = []
        self.manager.settings["streams"] = streams
        return [dict(s) for s in streams]

    def _note(self, text: str) -> None:
        notes = getattr(self.notes, "items", None)
        if notes is not None and text not in notes:
            notes.append(text)

    def settings_zone(self) -> str:
        try:
            zone = (self.up.notify_context().get("timezone") or {}).get("effective")
            if zone:
                periods.zone(zone)
                return zone
        except (Missing, ValueError):
            pass
        return self.cfg.server_timezone

    def instance(self) -> str:
        try:
            return self.up.notify_context().get("instance_name") or self.cfg.default_instance
        except Missing:
            return self.cfg.default_instance

    def public_url(self) -> str:
        try:
            return self.up.notify_context().get("public_url") or ""
        except Missing:
            return ""

    # ------------------------------------------------------------------ capabilities and inputs
    def capabilities(self) -> dict[str, Any]:
        now = self.clock()
        try:
            status = self.up.metrics.get("/v1/reports/status") or {}
            backfill = status.get("backfill") or {}
            data_from = status.get("data_from")
            rollup = {"error": "", "source": "metrics-service"}
        except Missing as exc:
            backfill, data_from, rollup = {"done": False, "pct": 0.0}, None, {"error": str(exc), "source": "metrics-service"}
        return {
            "pdf": r.pdf_available(), "pdf_detail": "" if r.pdf_available() else r.PDF_UNAVAILABLE,
            "xlsx": True, "formats": list(FORMATS),
            "timezone": {"effective": self.settings_zone(), "mode": "server", "source": "notification-service timezone"},
            "data_from": data_from, "backfill": backfill, "rollup": rollup,
            "tr101290_exact_from": None,
            "destinations": self.manager.notifier.email_destinations(),
            "presets": [{"id": p, "label": periods.PRESET_LABELS[p]} for p in periods.PRESETS],
            "sections": [{"id": s, "label": output.SECTION_TITLES[s]} for s in cp.SECTIONS],
            "defaults": {"options": DEFAULT_OPTIONS, "sections": cp.NEW_SECTIONS},
            "limits": {**LIMITS, "max_range_days": 400, "active_windows": MAX_ACTIVE_WINDOWS},
            "public_url": self.public_url(),
            "served_by": "report-service", "version": self.cfg.version, "generated": now,
        }

    def inputs(self) -> list[dict[str, Any]]:
        configured = self._configured()
        out = [{"id": s["id"], "name": s.get("name") or s["id"], "enabled": bool(s.get("enabled", True)), "removed": False,
                "protocol": str(s.get("url") or "").split(":", 1)[0].lower()} for s in configured]
        known = {s["id"] for s in configured}
        for sid, row in sorted(self.rs.latest_history().items()):
            if sid not in known:
                out.append({"id": sid, "name": row["name"] or sid, "enabled": False, "removed": True, "protocol": row.get("protocol") or ""})
                known.add(sid)
        return out

    # ------------------------------------------------------------------ data
    def _scope_ids(self, definition: dict[str, Any]) -> set[str] | None:
        """Input ids an explicit scope names (sets resolved), None for "all"."""
        scope = definition.get("scope") or {}
        if scope.get("all") or not (scope.get("inputs") or scope.get("sets")):
            return None
        ids = set(scope.get("inputs") or [])
        members = {s["id"]: set(s.get("inputs") or []) for s in self.rs.docs("sets")}
        for set_id in scope.get("sets") or []:
            ids |= members.get(set_id, set())
        return ids

    def load(self, definition: dict[str, Any], period: dict[str, Any], now: float) -> dict[str, Any]:
        start, end = float(period["from"]), float(period["to"])
        notes: list[str] = []
        self.notes.items = notes
        configured = {s["id"]: s for s in self._configured()}
        history = self.rs.history(end)
        scope = self._scope_ids(definition)
        try:
            known = set(self.up.metric_sources())
        except Missing as exc:
            known = set()
            notes.append(f"Availability data is {exc}.")
        sids = sorted(known | set(configured) | set(history) if scope is None else scope)
        b0, b1 = bucket_of(start) - BUCKET_S, bucket_of(end) + 2 * BUCKET_S
        lead = start - REASON_LOOKBACK_S
        states: dict[str, Any] = {"intervals": {}, "coverage": {}}
        buckets: list[dict[str, Any]] = []
        codes: list[tuple] = []
        reasons: list[list[Any]] = []
        if known:
            try:
                states = self.up.states([s for s in sids if s in known], lead, end)
                buckets = self.up.aggregates([s for s in sids if s in known], start, end)
            except Missing as exc:
                notes.append(f"Availability data is {exc}.")
        count_ids = None if scope is None else sorted(scope)
        try:
            codes, reasons = self.up.alarm_counts(count_ids, b0, b1, lead - 30, end + 15)
        except Missing as exc:
            notes.append(f"Alarm counts are {exc}; the alarm and TR 101 290 sections are empty and outage reasons read 'no packets'.")
        try:
            codes += self.up.scte35_counts(count_ids, b0, b1)
        except Missing as exc:
            notes.append(f"SCTE-35 counts are {exc}.")
        try:
            cov = self.up.coverage(start, end)
        except Missing as exc:
            cov = {}
            notes.append(f"Monitoring health is {exc}.")
        by_source: dict[str, list[list[Any]]] = {}
        for a in sorted(reasons, key=lambda a: (a[1], a[0])):
            by_source.setdefault(a[1], []).append(a)
        intervals: dict[str, list[list[Any]]] = {}
        last_sample = states.get("last_sample") or {}
        for sid, ivs in (states.get("intervals") or {}).items():
            clipped = self._intervals(sid, ivs, configured, history, last_sample, by_source, lead, start, end)
            if clipped:
                intervals[sid] = clipped
        method2: dict[str, Any] = {}
        if str((definition.get("options") or {}).get("availability_method", 2)) != "1":
            method2 = self._load_method2([s for s in sids if s in known], configured, history, by_source, start, end, now, notes)
        streams: dict[str, dict[str, Any]] = {}
        for sid, rows in history.items():
            last = rows[-1]
            streams[sid] = {"id": sid, "name": last["name"] or sid, "removed": bool(last["removed"]), "protocol": last.get("protocol") or ""}
        for sid, s in configured.items():
            status = "running" if s.get("enabled", True) else "disabled"
            tail = (intervals.get(sid) or [[0, 0, "", ""]])[-1]
            if status == "running" and tail[2] == NO_SIGNAL and tail[1] >= end - 5:
                status = f"no signal since {r.fmt_datetime(tail[0], self.zone_of(definition))}"
            streams[sid] = {"id": sid, "name": s.get("name") or sid, "removed": False, "enabled": bool(s.get("enabled", True)),
                            "protocol": str(s.get("url") or "").split(":", 1)[0].lower(),
                            "expected_bitrate_bps": s.get("expected_bitrate_bps") or 0, "status_now": status}
        coverage = states.get("coverage") or {}
        host = cov.get("host") or {}
        if cov.get("events_truncated"):
            notes.append("More than 20,000 monitoring events in the period: the counts cover the first 20,000.")
        return {
            "wide": method2.get("wide") or {}, "ses": method2.get("ses") or {},
            "now": now, "instance": self.instance(), "version": self.cfg.version, "streams": streams, "intervals": intervals,
            "buckets": buckets, "codes": codes, "history": history, "sets": self.rs.docs("sets"), "maintenance": self.rs.docs("maintenance"),
            "events": [{k: e.get(k) for k in ("ts", "severity", "source", "code", "message")} for e in cov.get("events") or []],
            "host": {"cpu_p95": host.get("cpu_p95"), "cpu_max": host.get("cpu_max"), "memory_max": host.get("memory_max"), "n": host.get("n", 0)},
            "coverage": {"data_from": coverage.get("data_from"), "backfill": coverage.get("backfill") or {"done": True},
                         "tr101290_exact_from": now, "tail_from": coverage.get("tail_from"),
                         "ses_exact_from": method2.get("ses_exact_from")},
        }

    def _intervals(self, sid: str, ivs: list[list[Any]], configured: dict[str, Any], history: dict[str, Any],
                   last_sample: dict[str, float], by_source: dict[str, list[list[Any]]], lead: float, start: float, end: float
                   ) -> list[list[Any]]:
        """One source's states as the monolith has them, clipped to [start, end); `lead`: where `ivs` begin."""
        ivs = [list(iv[:4]) + [""] * (4 - len(iv[:4])) for iv in ivs]
        if sid not in configured and sid not in history:
            # never configured as far as we know: no unknown time after its last sample (the monolith rolls such an input with
            # enabled_now=False, so it writes no trailing unknown); gaps between samples stay unknown
            last = last_sample.get(sid)
            ivs = [iv for iv in ivs if not (iv[2] == UNKNOWN and (last is None or iv[0] >= last - 1e-6))]
        assign_reasons(ivs, by_source.get(sid, []))
        off = _spans_disabled(history.get(sid, []), lead, end)
        kept: list[list[Any]] = []
        for s, e, state, reason in ivs:
            if state == UNKNOWN and off:
                kept += [[a, b, state, reason] for a, b in cp._subtract(s, e, off)]
            else:
                kept.append([s, e, state, reason])
        clipped = [[max(s, start), min(e, end), state, reason] for s, e, state, reason in kept if e > start and s < end]
        return merge_touching(clipped)

    def _load_method2(self, sids: list[str], configured: dict[str, Any], history: dict[str, Any],
                      by_source: dict[str, list[list[Any]]], start: float, end: float, now: float, notes: list[str]
                      ) -> dict[str, Any]:
        """`ReportService._load_method2` of the monolith on metrics-service states."""
        lo, hi = bucket_of(start - ses.MARGIN_S), min(end + ses.MARGIN_S, max(end, now))
        if not sids:
            return {}
        try:
            states = self.up.states(sids, lo, hi)
        except Missing as exc:
            notes.append(f"Availability data around the period is {exc}.")
            return {}
        pieces = states.get("ses")
        if pieces is None:
            notes.append("metrics-service does not send per-second flags yet (an older release): availability counts signal loss only.")
        wide: dict[str, list[list[Any]]] = {}
        out: dict[str, list[list[Any]]] = {}
        for sid, ivs in (states.get("intervals") or {}).items():
            clipped = self._intervals(sid, ivs, configured, history, states.get("last_sample") or {}, by_source, lo, lo, hi)
            if not clipped:
                continue
            wide[sid] = clipped
            out[sid] = ses.fill([], clipped, [], lo, hi) if pieces is None else pieces.get(sid, [])
        return {"wide": wide, "ses": out, "ses_exact_from": (states.get("coverage") or {}).get("ses_exact_from")}

    def report(self, definition: dict[str, Any], now: float | None = None, period: dict[str, Any] | None = None) -> dict[str, Any]:
        out = super().report(definition, now, period)
        notes = getattr(self.notes, "items", None) or []
        if notes:
            out["meta"]["data_notes"] = notes + list(out["meta"].get("data_notes") or [])
            if "onepage" in out:      # the notes above name services and addresses: the one page only says that they exist
                out["onepage"]["notes"].append(onepage.INCOMPLETE)
        out["meta"]["served_by"] = "report-service"
        self.notes.items = None
        return out

    # ------------------------------------------------------------------ source history (leader, every sources_interval_s)
    def sync_sources(self, now: float | None = None) -> int:
        """The monolith rollup's `sync_sources`: compare source-registry's inputs with the last history row per input; append changes."""
        now = self.clock() if now is None else now
        configured = {s["id"]: s for s in self.up.configured()}         # Missing propagates: never mark everything removed on an outage
        latest = self.rs.latest_history()
        rows = []
        for sid, item in configured.items():
            name = str(item.get("name") or sid)
            enabled = bool(item.get("enabled", True))
            protocol = str(item.get("url") or "").split(":", 1)[0].lower()
            last = latest.get(sid)
            if last is None or last["name"] != name or bool(last["enabled"]) != enabled or last["removed"]:
                rows.append((now, sid, name, enabled, False, protocol))
        for sid, last in latest.items():
            if sid not in configured and not last["removed"]:
                rows.append((now, sid, last["name"], False, True, last.get("protocol") or ""))
        self.rs.append_history(rows)
        return len(rows)

    # ------------------------------------------------------------------ housekeeping (leader, hourly)
    def housekeeping(self, now: float | None = None) -> dict[str, Any]:
        now = self.clock() if now is None else now
        run_cutoff = now - self.cfg.file_days * 86400
        out: dict[str, Any] = {"stale_failed": self.rs.fail_stale_runs(self.cfg.stale_run_s)}
        try:
            self.prune_files(run_cutoff)
        except OSError as exc:
            log("files.prune_failed", level="warning", error=str(exc)[:200])
        out.update(self.rs.prune(now - self.cfg.history_days * 86400, run_cutoff))
        return out

    def new_id(self) -> str:
        return secrets.token_hex(8)
