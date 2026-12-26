"""Live-stream reports in the monolith: service object and the `/api/reports*` routes (cycle 22 W2, design 5.1).

`ReportService` is created by `MonitorManager` (it owns the rollup thread, the scheduler thread and the export worker) and
`ApiHandler._reports` in app.py forwards every `/api/reports...` request to `ReportService.handle()`.

Routes (POST bodies are JSON and must be sent as application/json):

    GET    /api/reports/capabilities                 pdf, zone, backfill progress, email destinations (no secrets)
    GET    /api/reports/inputs                       inputs for the scope picker (configured + removed with history)
    GET    /api/reports/definitions                  POST (create/update, `revision`)    DELETE /definitions/{id}
    GET    /api/reports/sets                         POST                                 DELETE /sets/{id}
    GET    /api/reports/maintenance                  POST                                 DELETE /maintenance/{id}
    POST   /api/reports/run       {id | definition, overrides}   report JSON + view (10 s budget, else 202 {run_id})
    POST   /api/reports/export    {id | definition, overrides, format | formats}   202 {run_id}
    GET    /api/reports/runs?limit=&definition=      run log;  GET /runs/{id}[?report=1];  GET /runs/{id}/file?format=
    POST   /api/reports/definitions/{id}/send {to?}  send now to the schedule's destinations (or one test address)
"""
from __future__ import annotations

import json
import logging
import math
import os
import platform
import queue
import re
import secrets
import shutil
import threading
import time
from pathlib import Path
from typing import Any

from . import channel_history, compute as cp, maintenance
from . import output, periods, ses
from . import render as r
from .rollup import Rollup, lower_priority
from .schedule import Scheduler
from .state import BUCKET_S, bucket_of, merge_touching
from .store import ConflictError, ReportStore

LOG = logging.getLogger("streamscope.reporting")
ID = re.compile(r"[a-z0-9]{8}")
INPUT_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
FORMATS = ("pdf", "xlsx", "csv", "html")
LIMITS = {"definitions": 50, "sets": 100, "maintenance": 100}
MAX_ACTIVE_WINDOWS = 20
RUN_BUDGET_S = 10.0
RAW_PENDING_S = 2 * 86400  # not yet backfilled time computed from raw rows per report and input
DEFAULT_OPTIONS = {"outage_min_s": 10, "merge_gap_s": 5, "unknown_as": "excluded", "maintenance": "exclude",
                   "sla_target_pct": 99.9, "top_n": 10, "availability_method": 2}


class NotFound(LookupError):
    pass


def _version() -> str:
    try:
        from importlib.metadata import version
        return version("streamscope")
    except Exception:  # noqa: BLE001
        return ""


def _name(value: Any, label: str, limit: int = 80) -> str:
    value = " ".join(str(value or "").split())
    if not value:
        raise ValueError(f"{label} needs a name")
    return value[:limit]


def _ids(values: Any, label: str, limit: int = 5000) -> list[str]:
    if values in (None, ""):
        return []
    if not isinstance(values, list) or len(values) > limit:
        raise ValueError(f"{label}: give a list of at most {limit} ids")
    out = []
    for v in values:
        v = str(v)
        if not INPUT_ID.fullmatch(v):
            raise ValueError(f"{label}: invalid id {v[:40]!r}")
        if v not in out:
            out.append(v)
    return out


def _num(data: dict[str, Any], key: str, low: float, high: float, label: str, integer: bool = True) -> float:
    try:
        value = float(data.get(key, DEFAULT_OPTIONS.get(key, low)))
    except (TypeError, ValueError):
        raise ValueError(f"{label} must be a number") from None
    if not low <= value <= high or value != value:
        raise ValueError(f"{label} must be between {low:g} and {high:g}")
    return int(value) if integer else value


class ReportService:
    def __init__(self, manager: Any) -> None:
        self.manager = manager
        self.store = manager.store
        self.rs = ReportStore(self.store)
        self.dir = Path(manager.settings.get("reports_dir") or Path(manager.settings["database"]).parent / "reports")
        self.rollup = Rollup(self.store, self._configured, settings=lambda: self.manager.settings,
                             on_prune=self.prune_files)
        self.scheduler = Scheduler(self)
        # 2.3.0: the same windows keep messages quiet and label the channel status
        self.calendar = maintenance.Cached(lambda: (self.rs.docs("maintenance"), self.rs.docs("sets")))
        notifier = getattr(manager, "notifier", None)
        if notifier is not None:
            notifier.planned = self.calendar.planned
        self.jobs: queue.Queue = queue.Queue()
        self.worker = threading.Thread(target=self._work, name="report-export", daemon=True)
        self.stop_event = threading.Event()
        self.run_slots = threading.BoundedSemaphore(2)
        self.results: dict[str, dict[str, Any]] = {}  # run_id -> report JSON of on-demand runs over the budget

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        self.rs.fail_interrupted_runs()
        self.rollup.start()
        self.scheduler.start()
        self.worker.start()

    def stop(self) -> None:
        self.stop_event.set()
        self.rollup.stop()
        self.scheduler.stop()
        self.jobs.put(None)

    # ------------------------------------------------------------------ context
    def _configured(self) -> list[dict[str, Any]]:
        with self.manager.lock:
            return [dict(s) for s in self.manager.settings.get("streams", [])]

    def settings_zone(self) -> str:
        return periods.server_zone(self.manager.settings)

    def zone_of(self, definition: dict[str, Any]) -> str:
        return periods.resolve_zone(definition.get("timezone"), self.settings_zone())

    def instance(self) -> str:
        try:
            return self.manager.notifier.settings.get("instance_name") or platform.node()
        except Exception:  # noqa: BLE001
            return platform.node()

    def public_url(self) -> str:
        try:
            return self.manager.notifier.settings.get("public_url") or ""
        except Exception:  # noqa: BLE001
            return ""

    # ------------------------------------------------------------------ capabilities and inputs
    def capabilities(self) -> dict[str, Any]:
        now = time.time()
        firsts = self.rs.first_interval()
        zone = self.settings_zone()
        return {
            "pdf": r.pdf_available(), "pdf_detail": "" if r.pdf_available() else r.PDF_UNAVAILABLE,
            "xlsx": True, "formats": list(FORMATS),
            "timezone": {"effective": zone, "mode": "server", "source": "config.json timezone" if
                         self.manager.settings.get("timezone") else "process zone"},
            "data_from": min(firsts.values()) if firsts else None,
            "backfill": self.rollup.backfill_state(now),
            "rollup": {"error": self.rollup.last_error, "lag_s": self.rollup.lag_s},
            "tr101290_exact_from": float(self.rs.meta("tr101290_exact_from") or now),
            "destinations": self.manager.notifier.email_destinations(),
            "presets": [{"id": p, "label": periods.PRESET_LABELS[p]} for p in periods.PRESETS],
            "sections": [{"id": s, "label": output.SECTION_TITLES[s]} for s in cp.SECTIONS],
            "defaults": {"options": DEFAULT_OPTIONS, "sections": cp.NEW_SECTIONS},
            "limits": {**LIMITS, "max_range_days": 400, "active_windows": MAX_ACTIVE_WINDOWS},
            "public_url": self.public_url(),
        }

    def inputs(self) -> list[dict[str, Any]]:
        configured = self._configured()
        out = [{"id": s["id"], "name": s.get("name") or s["id"], "enabled": bool(s.get("enabled", True)), "removed": False,
                "protocol": str(s.get("url") or "").split(":", 1)[0].lower()} for s in configured]
        known = {s["id"] for s in configured}
        for sid, row in sorted(self.rs.latest_history().items()):
            if sid not in known:
                out.append({"id": sid, "name": row["name"] or sid, "enabled": False, "removed": True,
                            "protocol": row.get("protocol") or ""})
                known.add(sid)
        for sid in sorted(self.rs.first_interval()):
            if sid not in known:
                out.append({"id": sid, "name": sid, "enabled": False, "removed": True, "protocol": ""})
        return out

    # ------------------------------------------------------------------ validation
    def normalise_definition(self, data: dict[str, Any], previous: dict[str, Any] | None = None) -> dict[str, Any]:
        if not isinstance(data, dict):
            raise ValueError("a report definition must be an object")
        did = data.get("id") if isinstance(data.get("id"), str) and ID.fullmatch(data["id"]) else secrets.token_hex(4)
        scope_in = data.get("scope") or {}
        scope = {"inputs": _ids(scope_in.get("inputs"), "Inputs"), "sets": _ids(scope_in.get("sets"), "Input sets", 100),
                 "all": bool(scope_in.get("all", not (scope_in.get("inputs") or scope_in.get("sets"))))}
        rng = data.get("range") or {}
        preset = rng.get("preset") or "yesterday"
        if preset not in periods.PRESETS:
            raise ValueError(f"unknown range {preset!r}")
        tzspec = str(data.get("timezone") or "settings")
        zone = periods.resolve_zone(tzspec, self.settings_zone())
        rng_out = {"preset": preset, "from": None, "to": None}
        if preset == "custom":
            tz = periods.zone(zone)
            a, b = periods.parse_local(rng.get("from"), tz), periods.parse_local(rng.get("to"), tz)
            if b <= a:
                raise ValueError("the end of the range must be after its start")
            if b - a > periods.MAX_RANGE_S:
                raise ValueError("a report covers at most 400 days")
            rng_out.update({"from": rng.get("from"), "to": rng.get("to")})
        sections = [s for s in (data.get("sections") or cp.NEW_SECTIONS) if s in cp.SECTIONS]
        o = data.get("options") or {}
        unknown_as = o.get("unknown_as", "excluded")
        maintenance = o.get("maintenance", "exclude")
        if unknown_as not in ("excluded", "down"):
            raise ValueError("unknown time must be 'excluded' or 'down'")
        if maintenance not in ("exclude", "ignore"):
            raise ValueError("maintenance must be 'exclude' or 'ignore'")
        method = str(o.get("availability_method", 2))
        if method not in ("1", "2"):
            raise ValueError("availability calculation must be 1 (as 2.1.0) or 2")
        options = {"availability_method": int(method), "outage_min_s": _num(o, "outage_min_s", 1, 300, "Outage threshold"),
                   "merge_gap_s": _num(o, "merge_gap_s", 0, 60, "Merge gap"),
                   "unknown_as": unknown_as, "maintenance": maintenance,
                   "sla_target_pct": _num(o, "sla_target_pct", 0, 100, "SLA target", integer=False),
                   "top_n": _num(o, "top_n", 1, 50, "Top offenders")}
        formats = [f for f in (data.get("formats") or ["pdf", "xlsx"]) if f in FORMATS] or ["xlsx"]
        sch_in = data.get("schedule") or {}
        destinations = {d["id"] for d in self.manager.notifier.email_destinations()}
        sch = {"enabled": bool(sch_in.get("enabled")), "freq": sch_in.get("freq") or "daily",
               "at": str(sch_in.get("at") or "07:00"), "weekday": int(sch_in.get("weekday") or 1),
               "monthday": int(sch_in.get("monthday") or 1),
               "destinations": [d for d in (sch_in.get("destinations") or []) if isinstance(d, str)],
               "attach": [f for f in (sch_in.get("attach") or ["pdf"]) if f in FORMATS] or ["pdf"],
               "subject": " ".join(str(sch_in.get("subject") or "").split())[:120]}
        if sch["freq"] not in periods.FREQ_PRESET:
            raise ValueError("schedule frequency must be daily, weekly or monthly")
        periods._hhmm(sch["at"])
        if not 1 <= sch["weekday"] <= 7:
            raise ValueError("schedule weekday must be 1 (Monday) to 7 (Sunday)")
        if not (1 <= sch["monthday"] <= 28 or sch["monthday"] == -1):
            raise ValueError("schedule day of month must be 1-28 or -1 (last day)")
        if sch["enabled"]:
            unknown = [d for d in sch["destinations"] if d not in destinations]
            if unknown:
                raise ValueError("schedule: choose email destinations from Admin > Notifications")
            if not sch["destinations"]:
                raise ValueError("schedule: choose at least one email destination")
        old = (previous or {}).get("schedule") or {}
        same = old.get("enabled") and all(old.get(k) == sch[k] for k in ("freq", "at", "weekday", "monthday"))
        sch["since"] = float(old.get("since") or time.time()) if same else (time.time() if sch["enabled"] else None)
        return {"id": did, "name": _name(data.get("name"), "Report"), "version": 1, "scope": scope, "range": rng_out,
                "timezone": tzspec, "sections": sections, "options": options, "formats": formats, "schedule": sch,
                "notes": str(data.get("notes") or "")[:2000]}

    def normalise_set(self, data: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(data, dict):
            raise ValueError("an input set must be an object")
        sid = data.get("id") if isinstance(data.get("id"), str) and ID.fullmatch(data["id"]) else secrets.token_hex(4)
        inputs = _ids(data.get("inputs"), "Input set")
        if not inputs:
            raise ValueError("an input set needs at least one input")
        return {"id": sid, "name": _name(data.get("name"), "Input set", 60), "inputs": inputs}

    def normalise_window(self, data: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(data, dict):
            raise ValueError("a maintenance window must be an object")
        wid = data.get("id") if isinstance(data.get("id"), str) and ID.fullmatch(data["id"]) else secrets.token_hex(4)
        scope_in = data.get("scope") or {}
        scope = {"inputs": _ids(scope_in.get("inputs"), "Inputs"), "sets": _ids(scope_in.get("sets"), "Input sets", 100),
                 "all": bool(scope_in.get("all"))}
        if not (scope["all"] or scope["inputs"] or scope["sets"]):
            raise ValueError("a maintenance window applies to some inputs, input sets or all inputs")
        zone = periods.resolve_zone(data.get("zone") or "settings", self.settings_zone())
        tz = periods.zone(zone)
        rec = data.get("recurrence") or "none"
        out = {"id": wid, "name": _name(data.get("name"), "Maintenance window", 60), "scope": scope, "recurrence": rec,
               "zone": zone}
        if rec == "weekly":
            weekday = int(data.get("weekday") or 1)
            if not 1 <= weekday <= 7:
                raise ValueError("weekday must be 1 (Monday) to 7 (Sunday)")
            periods._hhmm(data.get("at"))
            duration = _num(data, "duration_s", 60, 7 * 86400, "Duration")
            out.update(weekday=weekday, at=str(data.get("at")), duration_s=duration)
        elif rec == "none":
            start, end = periods.parse_local(data.get("start"), tz), periods.parse_local(data.get("end"), tz)
            if end <= start:
                raise ValueError("the window must end after it starts")
            if end - start > 31 * 86400:
                raise ValueError("a one-off window lasts at most 31 days")
            out.update(start=start, end=end)
        else:
            raise ValueError("recurrence must be none or weekly")
        return out

    # ------------------------------------------------------------------ data
    def resolve(self, body: dict[str, Any]) -> dict[str, Any]:
        """The definition of a run: a stored one (`id`) or an unsaved one (`definition`), plus `overrides`."""
        if body.get("id"):
            stored = self.rs.doc("definitions", str(body["id"]))
            if stored is None:
                raise NotFound("report definition not found")
            base = dict(stored)
        elif isinstance(body.get("definition"), dict):
            base = dict(body["definition"])
            base.setdefault("name", "Ad hoc report")
        else:
            raise ValueError("give a report id or a definition")
        overrides = body.get("overrides") or {}
        if not isinstance(overrides, dict):
            raise ValueError("overrides must be an object")
        for key in ("range", "timezone", "sections", "scope", "name"):
            if key in overrides:
                base[key] = overrides[key]
        if "options" in overrides:
            base["options"] = {**(base.get("options") or {}), **(overrides.get("options") or {})}
        definition = self.normalise_definition({**base, "schedule": {**(base.get("schedule") or {}), "enabled": False}})
        definition["id"] = base.get("id") if body.get("id") else ""
        definition["schedule"] = base.get("schedule") or definition["schedule"]
        return definition

    def load(self, definition: dict[str, Any], period: dict[str, Any], now: float) -> dict[str, Any]:
        start, end = float(period["from"]), float(period["to"])
        configured = {s["id"]: s for s in self._configured()}
        history = self.rs.history(end)
        intervals = self.rs.intervals(start, end)
        b0, b1 = bucket_of(start) - BUCKET_S, bucket_of(end) + 2 * BUCKET_S
        buckets = self.rs.buckets(b0, b1)
        codes = self.rs.codes(b0, b1)
        sids = set(configured) | set(intervals) | set((definition.get("scope") or {}).get("inputs") or [])
        # Raw parts (nothing written): the live tail from each input's rollup cursor to the end, and, while the backfill
        # is still running, a not yet backfilled part of the period when it is short (at most RAW_PENDING_S per input).
        tail_from = None
        bf_meta = self.rs.meta_prefix("bf")
        t0 = self.rollup._t0(now)
        for sid in sorted(sids):
            enabled = bool(configured.get(sid, {}).get("enabled", False))
            spans = []
            cursor = self.rollup.live_cursor(sid, now)
            if max(cursor, bucket_of(start)) < end:
                spans.append((max(cursor, bucket_of(start)), end))
                tail_from = spans[-1][0] if tail_from is None else min(tail_from, spans[-1][0])
            pending_hi = float(bf_meta[f"bf:{sid}"]) if f"bf:{sid}" in bf_meta else (t0 if "bf_init" not in bf_meta else None)
            pending_lo = float(bf_meta.get(f"bf_lo:{sid}", 0))
            if pending_hi is not None and start < pending_hi and pending_hi > pending_lo:
                a, b = max(bucket_of(start), int(pending_lo)), min(int(pending_hi), bucket_of(end) + BUCKET_S, cursor)
                if a < b and b - a <= RAW_PENDING_S:
                    spans.append((a, b))
            for a, b in spans:
                window, tail_codes = self.rollup.tail(sid, a, b, enabled)
                ivs = [[max(s0, start), min(e0, end), state, reason] for s0, e0, state, reason in window.intervals
                       if e0 > start and s0 < end]
                if ivs:
                    intervals[sid] = merge_touching(intervals.get(sid, []) + ivs)
                for bucket, row in window.buckets.items():
                    buckets.append({"stream_id": sid, "bucket": bucket, **row})
                codes += [(sid, *c) for c in tail_codes]
        streams: dict[str, dict[str, Any]] = {}
        for sid, rows in history.items():
            last = rows[-1]
            streams[sid] = {"id": sid, "name": last["name"] or sid, "removed": bool(last["removed"]),
                            "protocol": last.get("protocol") or ""}
        live = {s["id"]: s for s in self.manager.streams()}
        for sid, s in configured.items():
            state = live.get(sid, {})
            status = state.get("status") or ("disabled" if not s.get("enabled", True) else "unknown")
            tail = (intervals.get(sid) or [[0, 0, "", ""]])[-1]
            if status == "running" and tail[2] == "no_signal" and tail[1] >= end - 5:
                status = f"no signal since {r.fmt_datetime(tail[0], self.zone_of(definition))}"
            elif status == "failed" and state.get("error"):
                status = f"failed: {str(state['error'])[:80]}"
            streams[sid] = {"id": sid, "name": s.get("name") or sid, "removed": False,
                            "enabled": bool(s.get("enabled", True)),
                            "protocol": str(s.get("url") or "").split(":", 1)[0].lower(),
                            "expected_bitrate_bps": s.get("expected_bitrate_bps") or 0, "status_now": status}
        with self.store._reading() as db:
            events = [dict(e) for e in db.execute("SELECT ts, severity, source, code, message FROM events WHERE ts>=? AND "
                                                   "ts<? ORDER BY ts", (start, end))]
            cpu = [row[0] for row in db.execute("SELECT cpu FROM host_metrics WHERE ts>=? AND ts<? AND cpu IS NOT NULL",
                                                (start, end))]
            mem = db.execute("SELECT MAX(memory) FROM host_metrics WHERE ts>=? AND ts<?", (start, end)).fetchone()[0]
        firsts = self.rs.first_interval()
        method2: dict[str, Any] = {}
        if str((definition.get("options") or {}).get("availability_method", 2)) != "1":
            method2 = self._load_method2(sids, configured, start, end, now)
        return {
            **method2,
            "now": now, "instance": self.instance(), "version": _version(), "streams": streams, "intervals": intervals,
            "buckets": buckets, "codes": codes, "history": history, "sets": self.rs.docs("sets"),
            "maintenance": self.rs.docs("maintenance"), "events": events,
            "host": {"cpu_p95": cp._p95(cpu), "cpu_max": max(cpu) if cpu else None, "memory_max": mem, "n": len(cpu)},
            "coverage": {"data_from": min(firsts.values()) if firsts else None, "backfill": self.rollup.backfill_state(now),
                         "tr101290_exact_from": float(self.rs.meta("tr101290_exact_from") or now), "tail_from": tail_from,
                         "ses_exact_from": float(self.rs.meta("ses_exact_from") or now)},
        }

    def _load_method2(self, sids: set[str], configured: dict[str, dict[str, Any]], start: float, end: float, now: float
                      ) -> dict[str, Any]:
        """``wide`` (intervals) and ``ses`` (pieces) with `ses.MARGIN_S` around the period, for availability method 2."""
        lo, hi = bucket_of(start - ses.MARGIN_S), min(end + ses.MARGIN_S, max(end, now))
        wide = self.rs.intervals(lo, hi)
        pieces, processed = self.rs.ses(lo, hi), self.rs.processed(lo, hi)
        bf_meta = self.rs.meta_prefix("bf")
        t0 = self.rollup._t0(now)
        for sid in sorted(set(sids) | set(wide)):
            enabled = bool(configured.get(sid, {}).get("enabled", False))
            spans = []
            cursor = self.rollup.live_cursor(sid, now)
            if max(cursor, lo) < hi:
                spans.append((max(cursor, lo), hi))
            pending_hi = float(bf_meta[f"bf:{sid}"]) if f"bf:{sid}" in bf_meta else (t0 if "bf_init" not in bf_meta else None)
            pending_lo = float(bf_meta.get(f"bf_lo:{sid}", 0))
            if pending_hi is not None and lo < pending_hi and pending_hi > pending_lo:
                a, b = max(lo, int(pending_lo)), min(int(pending_hi), bucket_of(hi) + BUCKET_S, cursor)
                if a < b and b - a <= RAW_PENDING_S:
                    spans.append((a, b))
            for a, b in spans:
                window, _ = self.rollup.tail(sid, a, b, enabled)
                ivs = [[max(s0, lo), min(e0, hi), state, reason] for s0, e0, state, reason in window.intervals
                       if e0 > lo and s0 < hi]
                if ivs:
                    wide[sid] = merge_touching(wide.get(sid, []) + ivs)
                pieces[sid] = [p for p in pieces.get(sid, []) if not a <= p[0] < b] + window.ses
                processed.setdefault(sid, set()).update(range(int(a), int(math.ceil(b)), BUCKET_S))
        return {"wide": wide, "ses": {sid: ses.fill(pieces.get(sid, []), ivs, processed.get(sid, ()), lo, hi)
                                      for sid, ivs in wide.items()}}

    # ------------------------------------------------------------------ channel history (2.5.0)
    def channel_history(self, hours: int, ids: list[str] | None = None, now: float | None = None) -> dict[str, Any]:
        """``/api/channels/history``: the stored severe pieces and no-signal intervals, plus the raw samples since each
        input's rollup cursor. Configured inputs only."""
        now = time.time() if now is None else now
        lo, since, until = channel_history.window(hours, now)
        wanted = [s["id"] for s in self._configured() if ids is None or s["id"] in set(ids)]
        intervals = self.rs.intervals(lo, until, wanted) if wanted else {}
        stored = self.rs.ses(lo, until)
        cursors = self.rs.meta_prefix("live:")
        t0 = float(self.rs.meta("backfill_until") or 0)          # no rollup yet: everything comes from the raw samples
        channels: dict[str, tuple[list, list]] = {}
        with self.store._reading() as db:
            present = any(r[1] == "ses_flags" for r in db.execute("PRAGMA table_info(metrics)"))
            columns = ",".join(c if c != "ses_flags" or present else "NULL" for c in ses.COLUMNS)
            for sid in wanted:
                tail = max(float(cursors.get(f"live:{sid}", t0)), lo, now - channel_history.TAIL_MAX_S)
                rows = db.execute(f"SELECT {columns} FROM metrics WHERE stream_id=? AND ts>? AND ts<=? ORDER BY ts",
                                  (sid, tail - channel_history.PREV_S, now)).fetchall()
                known, severe = channel_history.sample_spans(rows, tail, until)
                for s, e, state, *_ in intervals.get(sid, []):
                    if state != "unknown" and s < tail:
                        known.append((s, min(e, tail)))
                        if state == "no_signal":
                            severe.append((s, min(e, tail), 1))
                severe += [(s, min(e, tail), flags) for s, e, flags in stored.get(sid, []) if s < tail]
                channels[sid] = (known, severe)
        return channel_history.forget_before(channel_history.document(channels, hours, since, until),
                                             channel_history.removal_times(self.rs.meta_prefix(channel_history.REMOVED_KEY)))

    def report(self, definition: dict[str, Any], now: float | None = None, period: dict[str, Any] | None = None
               ) -> dict[str, Any]:
        now = now or time.time()
        zone = self.zone_of(definition)
        period = period or periods.period(definition.get("range"), zone, now)
        data = self.load(definition, period, now)
        report = cp.compute(definition, period, zone, data)
        if definition.get("notes"):
            report["meta"]["notes"] = definition["notes"]
        return report

    # ------------------------------------------------------------------ runs
    def _new_run(self, definition: dict[str, Any], trigger: str, period: dict[str, Any], zone: str,
                 data: dict[str, Any] | None = None, status: str = "queued") -> dict[str, Any] | None:
        run = {"id": secrets.token_hex(8), "definition_id": definition.get("id") or "", "name": definition["name"],
               "trigger": trigger, "period_start": period["from"], "period_end": period["to"], "zone": zone,
               "status": status, "created": time.time(), "data": {"label": period["label"], **(data or {})}}
        return run if self.rs.add_run(run) else None

    def run_now(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        definition = self.resolve(body)
        now = time.time()
        zone = self.zone_of(definition)
        period = periods.period(definition.get("range"), zone, now)
        run = self._new_run(definition, "ui", period, zone, status="running")
        holder: dict[str, Any] = {}

        def work() -> None:
            with self.run_slots:
                try:
                    report = self.report(definition, now, period)
                    holder["report"] = report
                    self._save_report(run["id"], report)
                    self.rs.update_run(run["id"], "done", time.time(), {"view": True})
                except Exception as exc:  # noqa: BLE001
                    holder["error"] = str(exc)
                    LOG.exception("report run failed")
                    self.rs.update_run(run["id"], "failed", time.time(), {"error": str(exc)[:300]})

        thread = threading.Thread(target=work, name="report-run", daemon=True)
        thread.start()
        thread.join(RUN_BUDGET_S)
        if thread.is_alive():
            return 202, {"run_id": run["id"], "status": "running"}
        if "error" in holder:
            raise ValueError(f"the report failed: {holder['error']}")
        return 200, {"run_id": run["id"], "report": holder["report"], "view": output.view(holder["report"])}

    def export(self, body: dict[str, Any]) -> dict[str, Any]:
        definition = self.resolve(body)
        formats = body.get("formats") or ([body["format"]] if body.get("format") else definition["formats"])
        formats = [f for f in formats if f in FORMATS]
        if not formats:
            raise ValueError("format must be pdf, xlsx, csv or html")
        now = time.time()
        zone = self.zone_of(definition)
        period = periods.period(definition.get("range"), zone, now)
        run = self._new_run(definition, "ui", period, zone, {"formats": formats})
        self.jobs.put({"run": run, "definition": definition, "period": period, "now": now, "formats": formats})
        return {"run_id": run["id"], "status": "queued"}

    def _work(self) -> None:
        lower_priority()
        while not self.stop_event.is_set():
            job = self.jobs.get()
            if job is None:
                return
            try:
                self._produce(job["run"], job["definition"], job["period"], job["now"], job["formats"])
            except Exception as exc:  # noqa: BLE001
                LOG.exception("report export failed")
                self.rs.update_run(job["run"]["id"], "failed", time.time(), {"error": str(exc)[:300]})

    def _run_dir(self, run_id: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{16}", run_id):
            raise NotFound("run not found")
        return self.dir / run_id

    def _save_report(self, run_id: str, report: dict[str, Any]) -> None:
        folder = self._run_dir(run_id)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "report.json").write_text(json.dumps(report, separators=(",", ":"), default=str))

    def _produce(self, run: dict[str, Any], definition: dict[str, Any], period: dict[str, Any], now: float,
                 formats: list[str], final: bool = True) -> tuple[dict[str, Any], r.BuildResult]:
        self.rs.update_run(run["id"], "running")
        report = self.report(definition, now, period)
        self._save_report(run["id"], report)
        zone = report["meta"]["period"]["zone"]
        tables = [t for _, t in output.tables(report)]
        result = r.build_outputs(formats, html=output.document(report), tables=tables, kind="report",
                                 name=definition["name"], period=period["label"], tz=zone, zone_label=zone)
        folder = self._run_dir(run["id"])
        files = []
        for out in result.outputs:
            (folder / out.filename).write_bytes(out.data)
            files.append({"format": out.format, "filename": out.filename, "size": out.size, "mime": out.mime})
        self.rs.update_run(run["id"], "done" if final else "sending", time.time() if final else None,
                           {"files": files, "unavailable": result.unavailable, "view": True})
        return report, result

    def run_file(self, run_id: str, fmt: str) -> tuple[bytes, str, str]:
        run = self.rs.run(run_id)
        if run is None:
            raise NotFound("run not found")
        item = next((f for f in run.get("files") or [] if f["format"] == fmt), None)
        if item is None:
            raise NotFound(f"no {fmt} file for this run")
        path = self._run_dir(run_id) / item["filename"]
        if not path.is_file():
            raise NotFound("the file was removed (report files are kept for report_file_days)")
        return path.read_bytes(), item["mime"], item["filename"]

    def run_detail(self, run_id: str, with_report: bool) -> dict[str, Any]:
        run = self.rs.run(run_id)
        if run is None:
            raise NotFound("run not found")
        if with_report:
            path = self._run_dir(run_id) / "report.json"
            if path.is_file():
                report = json.loads(path.read_text())
                run["report"] = report
                run["view"] = output.view(report)
        return run

    # ------------------------------------------------------------------ delivery
    def run_scheduled(self, definition: dict[str, Any], period: dict[str, Any], run_at: float) -> bool:
        zone = self.zone_of(definition)
        run = self._new_run(definition, "schedule", period, zone, {"run_at": run_at})
        if run is None:
            return False  # already claimed (restart, or a second scheduler)
        try:
            self._deliver(run, definition, period, time.time(), None)
        except Exception as exc:  # noqa: BLE001
            LOG.exception("scheduled report failed")
            self.rs.update_run(run["id"], "failed", time.time(), {"error": str(exc)[:300]})
        return True

    def send_now(self, definition_id: str, to: str = "") -> dict[str, Any]:
        stored = self.rs.doc("definitions", definition_id)
        if stored is None:
            raise NotFound("report definition not found")
        sch = stored.get("schedule") or {}
        if not sch.get("destinations"):
            raise ValueError("choose an email destination in the report's schedule first")
        zone = self.zone_of(stored)
        now = time.time()
        preset = periods.FREQ_PRESET.get(sch.get("freq", "daily"), "yesterday") if sch.get("enabled") else \
            (stored.get("range") or {}).get("preset", "yesterday")
        rng = stored.get("range") if preset == "custom" else {"preset": preset}
        period = periods.period(rng, zone, now)
        run = self._new_run(stored, "manual", period, zone, {"to": "test address" if to else ""})
        return self._deliver(run, stored, period, now, to or None)

    def _deliver(self, run: dict[str, Any], definition: dict[str, Any], period: dict[str, Any], now: float,
                 to: str | None) -> dict[str, Any]:
        sch = definition.get("schedule") or {}
        attach = list(sch.get("attach") or ["pdf"])
        if "pdf" in attach and not r.pdf_available():  # design 8.1: without WeasyPrint the mail carries XLSX and HTML
            attach = [f for f in attach if f != "pdf"] + [f for f in ("xlsx", "html") if f not in attach]
        report, result = self._produce(run, definition, period, now, attach, final=False)
        attached, left = r.fit_attachments(result.outputs)
        base = self.public_url()
        link = f"{base}/#reports/{run['id']}" if base else ""
        text, html = output.email(report, link, [o.filename for o in attached], [o.filename for o in left])
        subject = sch.get("subject") or f"[StreamInsight] {definition['name']}: {period['label']}"
        payload = {"subject": subject, "text": text, "html": html, "instance": self.instance(),
                   "attachments": [o.attachment() for o in attached]}
        deliveries = []
        for cid in (sch.get("destinations") or [])[: 1 if to else None]:
            res = self.manager.notifier.send_report(cid, payload, to=to or "")
            deliveries.append({"destination": cid, **res})
        ok = bool(deliveries) and all(d["ok"] for d in deliveries)
        self.rs.update_run(run["id"], "done" if ok else "failed", time.time(),
                           {"delivery": deliveries, "attached": [o.filename for o in attached],
                            "left_out": [o.filename for o in left], **({} if ok else {"error": "; ".join(
                                d.get("error", "") for d in deliveries if not d["ok"]) or "no destination"})})
        return {"run_id": run["id"], "ok": ok, "delivery": deliveries}

    # ------------------------------------------------------------------ retention of files
    def prune_files(self, cutoff: float) -> None:
        if not self.dir.is_dir():
            return
        for child in self.dir.iterdir():
            try:
                if child.is_dir() and re.fullmatch(r"[0-9a-f]{16}", child.name) and child.stat().st_mtime < cutoff:
                    shutil.rmtree(child, ignore_errors=True)
            except OSError:
                pass

    # ------------------------------------------------------------------ documents
    def save(self, kind: str, body: dict[str, Any]) -> dict[str, Any]:
        doc = body.get("definition") or body.get("set") or body.get("window") or body
        if not isinstance(doc, dict):
            raise ValueError("send the object to save")
        revision = body.get("revision") if isinstance(body.get("revision"), str) else None
        if kind == "definitions":
            previous = self.rs.doc("definitions", doc.get("id")) if isinstance(doc.get("id"), str) else None
            item = self.normalise_definition(doc, previous)
        elif kind == "sets":
            item = self.normalise_set(doc)
        else:
            item = self.normalise_window(doc)
            now = time.time()
            active = [w for w in self.rs.docs("maintenance") if w["id"] != item["id"] and
                      (w.get("recurrence") == "weekly" or float(w.get("end") or 0) > now)]
            if (item["recurrence"] == "weekly" or item.get("end", 0) > now) and len(active) >= MAX_ACTIVE_WINDOWS:
                raise ValueError(f"at most {MAX_ACTIVE_WINDOWS} maintenance windows can be active or upcoming")
        saved = self.rs.save_doc(kind, item, revision, LIMITS[kind])
        self._calendar_changed()
        return saved

    def _calendar_changed(self) -> None:
        calendar = getattr(self, "calendar", None)          # report-service has none: its readers ask over HTTP
        if calendar is not None:
            calendar.invalidate()

    # ------------------------------------------------------------------ HTTP
    def handle(self, method: str, path: str, query: dict[str, str], body: dict[str, Any] | None
               ) -> tuple[int, str, Any, dict[str, str]]:
        """Returns (status, "json" | content type, payload, headers). Raises ValueError (400), NotFound (404),
        ConflictError (409)."""
        parts = [p for p in path.split("/")[3:] if p]  # after /api/reports
        head = parts[0] if parts else ""
        if method == "GET":
            if parts == ["capabilities"]:
                return 200, "json", self.capabilities(), {}
            if parts == ["inputs"]:
                return 200, "json", {"inputs": self.inputs()}, {}
            if parts and head in ("definitions", "sets", "maintenance") and len(parts) == 1:
                return 200, "json", {head: self.rs.docs(head)}, {}
            if parts == ["runs"]:
                limit = max(1, min(200, int(query.get("limit") or 50)))
                runs = self.rs.runs(limit, query.get("definition") or None)
                return 200, "json", {"runs": runs, "queue": self.jobs.qsize()}, {}
            if head == "runs" and len(parts) == 2:
                return 200, "json", self.run_detail(parts[1], query.get("report") == "1"), {}
            if head == "runs" and len(parts) == 3 and parts[2] == "file":
                data, mime, filename = self.run_file(parts[1], query.get("format") or "")
                return 200, mime, data, {"Cache-Control": "no-store",
                                         "Content-Disposition": f'attachment; filename="{filename}"'}
        elif method == "POST":
            body = body or {}
            if parts and head in ("definitions", "sets", "maintenance") and len(parts) == 1:
                return 200, "json", self.save(head, body), {}
            if head == "definitions" and len(parts) == 3 and parts[2] == "send":
                return 200, "json", self.send_now(parts[1], str(body.get("to") or "")), {}
            if parts == ["run"]:
                status, payload = self.run_now(body)
                return status, "json", payload, {}
            if parts == ["export"]:
                return 202, "json", self.export(body), {}
        elif method == "DELETE":
            if head in ("definitions", "sets", "maintenance") and len(parts) == 2:
                if not self.rs.delete_doc(head, parts[1]):
                    raise NotFound("not found")
                self._calendar_changed()
                return 200, "json", {"deleted": parts[1]}, {}
        raise NotFound("unknown report route")


__all__ = ["ReportService", "NotFound", "ConflictError"]
