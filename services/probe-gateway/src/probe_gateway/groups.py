"""Cycle 30 WP4: multi-stream (companion) capture over NATS (docs/design/cycle30-multi-capture.md sections 5 and 6).

The coordinator of the monolith (MonitorManager.start_capture_group & co, archive/cycles-0-25:docs/cycle30-wp1-implementation.md) re-done for the cluster with
the very same planner (`streamscope.capturegroup`): plan -> parallel fan-out of one command per member -> all or nothing (rollback) ->
the response document of 6.2. Stop and disarm by group id are scatter-gather requests on core NATS (5.4); the gateway keeps no state.

Contract assumed toward probe-worker (WP3), all names in natscmd.GROUP_VERBS / GROUP_SCATTER:

  si.v1.probe.cmd.<id>.group_start   args {"spec": <planner member spec: group, meta, name_suffix, analyze, start_at, pre_s, include_buffer,
                                       duration_s, source>}  result = the worker's recording state (name, cmd_latency_ms, group ...)
                                       plus `probe_time` (probe wall clock when it replied; the gateway derives clock_offset_ms from it)
  si.v1.probe.cmd.<id>.group_stop    args {"stop_at": float|null, "reason": str|null, "delete": bool}   result = stop_recording info
  si.v1.probe.cmd.<id>.group_buffer  args {"spec": <member spec: group, meta, name_suffix, analyze, since, until, source>}
                                       result {"path", "name", "analysis_id"}; args {"discard": "<path>"} deletes a snapshot (rollback)
  si.v1.probe.cmd.<id>.group_arm     args {"spec": <member spec: group, meta, name_suffix, trigger, source_head, source_tail, input>}
                                       result = trigger state (or null)
  si.v1.probe.cmd.<id>.group_disarm  args {"group_id": gid}   result = trigger state
  si.v1.capture.group.<gid>.stop     request {"v":1,"args":{"t1": float, "reason": "stopped manually"}}; every member of the group replies
  si.v1.capture.group.<gid>.disarm   request {"v":1,"args":{}}; ...
      reply {"ok": true, "result": {"index", "stream_id", "label", "size", "siblings": [stream ids by index], "labels": [...],
             "state": "stopped" | "not recording" | "disarmed", "name", "bytes", "reason", "analysis_id", ...rest of the stop info}}
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from streamscope import capturegroup
from streamscope.capturegroup import GroupError, NoSuchGroup
from streamscope.monitor import clean_capture_meta

from . import natscmd
from .config import Config
from .crmap import engine_of
from .informer import SourceCache
from .metrics import Metrics
from .natscmd import Bus, BusTimeout, BusUnavailable, NoResponders

ROLLBACK_TIMEOUT_S = 15.0
STATE_TIMEOUT_S = natscmd.VERBS["state"]
NO_RECORDING = "no recording is running in this group"
UNREACHABLE = "no reply from the probe"
# keys of a scatter-gather reply that belong to the envelope, not to the member's stop info
ENVELOPE = ("index", "stream_id", "label", "size", "siblings", "labels", "state", "group", "measured", "probe_time")


@dataclass
class Outcome:
    """One member's command: a reply (ok / error) or a bus exception, with the gateway's send and receive instants."""
    index: int = 0
    ok: bool = False
    result: Any = None
    error: str = ""
    status: int = 0
    exc: BaseException | None = None
    sent: float = 0.0
    received: float = 0.0

    @property
    def old_probe(self) -> bool:
        return not self.ok and self.exc is None and self.status == natscmd.OLD_PROBE_STATUS and self.error == natscmd.OLD_PROBE_ERROR

    def as_reply(self) -> dict[str, Any]:
        return {"index": self.index, "ok": self.ok, "error": self.error}


class GroupOps:
    def __init__(self, bus: Callable[[], Bus | None], cache: SourceCache, cfg: Config, metrics: Metrics,
                 clock: Callable[[], float] = time.time) -> None:
        self._bus, self.cache, self.cfg, self.metrics, self.clock = bus, cache, cfg, metrics, clock

    # ------------------------------------------------------------------ plumbing
    @property
    def settings(self) -> dict[str, Any]:
        return self.cfg.group_settings()

    def capabilities(self) -> dict[str, Any]:
        return capturegroup.capabilities(self.settings)

    def _need_bus(self) -> Bus:
        bus = self._bus()
        if bus is None:
            raise BusUnavailable()
        return bus

    def _call(self, index: int, source_id: str, verb: str, args: dict[str, Any] | None = None, timeout: float | None = None) -> Outcome:
        out = Outcome(index=index, sent=self.clock())
        try:
            bus = self._need_bus()
            if not natscmd.valid_subject_token(source_id):
                raise NoResponders()
            self.metrics.inc("gateway_nats_requests_total", verb=verb)
            res = natscmd.call(bus, source_id, verb, args, timeout)
            out.ok, out.result, out.error, out.status = res.ok, res.result, res.error, res.status
            self.metrics.inc("gateway_nats_total", outcome="ok" if res.ok else "probe_error")
        except (NoResponders, BusTimeout, BusUnavailable) as exc:
            out.exc = exc
            self.metrics.inc("gateway_nats_total", outcome={NoResponders: "no_responders", BusTimeout: "timeout"}.get(type(exc), "bus_down"))
        out.received = self.clock()
        return out

    @staticmethod
    def _parallel(items: list[Any], fn: Callable[[Any], Any]) -> list[Any]:
        results: list[Any] = [None] * len(items)

        def run(i: int) -> None:
            results[i] = fn(items[i])

        threads = [threading.Thread(target=run, args=(i,), daemon=True) for i in range(len(items))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        return results

    # ------------------------------------------------------------------ planning
    def _inputs(self, data: dict[str, Any]) -> list[dict[str, Any]]:
        """The planner's `inputs` for the requested ids: CR (name, enabled, capture_seconds) + the probe's `state` verb (status, bitrate,
        recording, trigger), asked in parallel. A source that is not an engine=probe LiveSource is simply absent (unknown input)."""
        ids: list[str] = []
        for sid in [data.get("stream_id")] + [c.get("stream_id") for c in data["companions"] if isinstance(c, dict)]:
            if isinstance(sid, str) and sid not in ids:
                obj = self.cache.by_source_id(sid)
                if obj is not None and engine_of(obj) == "probe":
                    ids.append(sid)

        def one(sid: str) -> tuple[dict[str, Any], Outcome | None]:
            spec = self.cache.spec_of(sid) or {}
            enabled = bool(spec.get("enabled", True))
            row = {"id": sid, "name": spec.get("displayName") or sid, "enabled": enabled, "status": "disabled",
                   "capture_seconds": int(spec.get("captureSeconds", 60) or 60), "bitrate_bps": 0, "recording": None, "trigger": None}
            if not enabled:
                return row, None
            out = self._call(0, sid, "state")
            state = out.result if out.ok and isinstance(out.result, dict) else {}
            row.update(status=state.get("status") or "stopped", bitrate_bps=(state.get("metrics") or {}).get("bitrate_bps") or 0,
                       recording=state.get("recording"), trigger=state.get("trigger"))
            return row, out

        pairs = self._parallel(ids, one)
        for _, out in pairs:                                   # a slow or unreachable bus is the bus's error, not "not running"
            if out is not None and isinstance(out.exc, (BusTimeout, BusUnavailable)):
                raise out.exc
        return [row for row, _ in pairs]

    def _plan(self, data: dict[str, Any], mode: str) -> dict[str, Any]:
        if not isinstance(data["companions"], list):
            raise ValueError("companions must be a list")
        meta = clean_capture_meta(data.get("meta") or {})
        # free_bytes=None: the gateway cannot see the capture volume; the size estimate is checked by nobody here, each probe still stops at
        # its own low-disk floor. write_bps_in_use=0: the gateway sees no recordings of sources outside the request.
        return capturegroup.plan(data, self._inputs(data), self.settings, self.clock(), mode=mode, meta=meta)

    # ------------------------------------------------------------------ start / buffer / arm (all or nothing)
    def _fan_out(self, planned: dict[str, Any], verb: str) -> list[Outcome]:
        def go(member: dict[str, Any]) -> Outcome:
            return self._call(member["index"], member["stream_id"], verb, {"spec": member["spec"]})

        return self._parallel(planned["members"], go)

    def _fail(self, planned: dict[str, Any], outs: list[Outcome], undo: Callable[[dict[str, Any], Outcome], None], op: str) -> None:
        """Roll back every member that may have started, then raise the first failed member's error (by index)."""
        members = {m["index"]: m for m in planned["members"]}
        self._parallel([o for o in outs if o.ok or isinstance(o.exc, BusTimeout)], lambda o: undo(members[o.index], o))
        failed = min((o for o in outs if not o.ok), key=lambda o: o.index)
        self.metrics.inc("gateway_group_total", op=op, outcome="failed")
        if failed.exc is not None:
            raise failed.exc
        if failed.old_probe:
            raise GroupError(natscmd.OLD_PROBE_TEXT.format(name=members[failed.index]["input_name"]))
        raise GroupError(capturegroup.start_failure(planned, [o.as_reply() for o in outs]))

    def _row(self, member: dict[str, Any], out: Outcome, state: str) -> dict[str, Any]:
        doc = out.result if isinstance(out.result, dict) else {}
        row = {"index": member["index"], "ok": True, "name": doc.get("name"), "state": state}
        if state == "recording":
            row["cmd_latency_ms"] = doc.get("cmd_latency_ms")
            probe_time = doc.get("probe_time")
            row["clock_offset_ms"] = round((float(probe_time) - (out.sent + out.received) / 2) * 1000, 1) if isinstance(probe_time, (int, float)) else 0.0
        return row

    @staticmethod
    def _main(out: Outcome) -> dict[str, Any]:
        doc = out.result if isinstance(out.result, dict) else {}
        return {k: v for k, v in doc.items() if k not in ("group", "probe_time")}

    def start(self, data: dict[str, Any]) -> dict[str, Any]:
        planned = self._plan(data, "record" if data.get("duration_s") else "manual")
        outs = self._fan_out(planned, "group_start")
        if not all(o.ok for o in outs):
            self._fail(planned, outs, lambda m, o: self._call(
                m["index"], m["stream_id"], "group_stop", {"stop_at": None, "reason": "group start failed", "delete": True}, ROLLBACK_TIMEOUT_S), "start")
        rows = [self._row(m, o, "recording") for m, o in zip(planned["members"], outs)]
        self.metrics.inc("gateway_group_total", op="start", outcome="ok")
        return {**self._main(outs[0]), "group": capturegroup.group_response(planned, rows, "recording")}

    def buffer(self, data: dict[str, Any]) -> dict[str, Any]:
        planned = self._plan(data, "buffer")
        outs = self._fan_out(planned, "group_buffer")

        def discard(member: dict[str, Any], out: Outcome) -> None:
            path = (out.result or {}).get("path") if isinstance(out.result, dict) else None
            if path:
                self._call(member["index"], member["stream_id"], "group_buffer", {"discard": path}, ROLLBACK_TIMEOUT_S)

        if not all(o.ok for o in outs):
            self._fail(planned, outs, discard, "buffer")
        rows = []
        for member, out in zip(planned["members"], outs):
            doc = out.result if isinstance(out.result, dict) else {}
            rows.append({"index": member["index"], "ok": True, "name": doc.get("name"), "path": doc.get("path"), "state": "saved",
                         "analysis_id": doc.get("analysis_id")})
        self.metrics.inc("gateway_group_total", op="buffer", outcome="ok")
        return {"path": rows[0]["path"], "analysis_id": rows[0]["analysis_id"], "group": capturegroup.group_response(planned, rows, "saved")}

    def arm(self, data: dict[str, Any]) -> dict[str, Any]:
        planned = self._plan(data, "trigger")
        gid = planned["group"]["id"]
        outs = self._fan_out(planned, "group_arm")
        if not all(o.ok for o in outs):
            self._fail(planned, outs, lambda m, o: self._call(m["index"], m["stream_id"], "group_disarm", {"group_id": gid}, ROLLBACK_TIMEOUT_S), "arm")
        rows = [{"index": m["index"], "ok": True, "state": "armed"} for m in planned["members"]]
        self.metrics.inc("gateway_group_total", op="arm", outcome="ok")
        # the probe replies {"trigger": state}; the monolith and the design return the flat trigger state plus "group"
        trigger = self._main(outs[0]).get("trigger")
        return {**(trigger if isinstance(trigger, dict) else {}), "group": capturegroup.group_response(planned, rows, "armed")}

    # ------------------------------------------------------------------ stop / disarm by group id (scatter-gather)
    def _gather(self, group_id: Any, op: str, args: dict[str, Any]) -> tuple[list[dict[str, Any]], list[Any], list[str]]:
        """(member reply documents by index, siblings, labels). Unknown, malformed or finished group id -> NoSuchGroup (404)."""
        if not capturegroup.valid_group_id(group_id):
            raise NoSuchGroup(str(group_id)[:40])
        results = natscmd.scatter(self._need_bus(), group_id, op, args)
        docs = [r.result for r in results if r.ok and isinstance(r.result, dict)]
        if not results:
            self.metrics.inc("gateway_group_total", op=op, outcome="unknown_group")
            raise NoSuchGroup(group_id)
        size = max([int(d["size"]) for d in docs if str(d.get("size", "")).isdigit()] or [len(results)])
        siblings = next((d["siblings"] for d in docs if isinstance(d.get("siblings"), list)), [None] * size)
        labels = next((d["labels"] for d in docs if isinstance(d.get("labels"), list)), [""] * size)
        size = max(size, len(siblings))
        by_index: dict[int, dict[str, Any]] = {}
        for doc in docs:
            if isinstance(doc.get("index"), int):
                by_index.setdefault(doc["index"], doc)
        slots = [by_index.get(i) for i in range(size)]
        return slots, list(siblings) + [None] * (size - len(siblings)), list(labels) + [""] * (size - len(labels))

    def stop(self, group_id: Any) -> dict[str, Any]:
        t1 = capturegroup.stop_plan(self.clock(), capturegroup.stop_margin(self.settings))
        slots, siblings, labels = self._gather(group_id, "stop", {"t1": t1, "reason": "stopped manually"})
        rows: list[dict[str, Any]] = []
        for i, doc in enumerate(slots):
            if doc is None:                                  # the member never answered within the gather window
                rows.append({"index": i, "stream_id": siblings[i], "label": labels[i], "name": None, "bytes": None, "reason": UNREACHABLE,
                             "analysis_id": None, "state": "unreachable"})
                continue
            rows.append({"index": i, "stream_id": doc.get("stream_id") or siblings[i], "label": doc.get("label", labels[i]),
                         "name": doc.get("name"), "bytes": doc.get("bytes"), "reason": doc.get("reason"),
                         "analysis_id": doc.get("analysis_id"), "state": doc.get("state") or "stopped"})
        stopped = [i for i, row in enumerate(rows) if row["state"] == "stopped"]
        if not stopped:
            self.metrics.inc("gateway_group_total", op="stop", outcome="none_recording")
            raise ValueError(NO_RECORDING)
        main = {k: v for k, v in (slots[stopped[0]] or {}).items() if k not in ENVELOPE}
        self.metrics.inc("gateway_group_total", op="stop", outcome="partial" if any(r["state"] == "unreachable" for r in rows) else "ok")
        return {**main, "group": capturegroup.stop_response({"id": group_id}, rows)}

    def disarm(self, group_id: Any) -> dict[str, Any]:
        slots, siblings, labels = self._gather(group_id, "disarm", {})
        rows = []
        for i, doc in enumerate(slots):
            if doc is None:
                rows.append({"index": i, "stream_id": siblings[i], "label": labels[i], "state": f"unreachable: {UNREACHABLE}"})
            else:
                rows.append({"index": i, "stream_id": doc.get("stream_id") or siblings[i], "label": doc.get("label", labels[i]),
                             "state": doc.get("state") or "disarmed"})
        self.metrics.inc("gateway_group_total", op="disarm", outcome="ok")
        return {"trigger": None, "group": {"id": group_id, "members": rows}}
