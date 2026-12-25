"""NATS command handler (design 4): `si.v1.probe.cmd.<source_id>.<verb>`, matching api/probe-cmd.schema.json verb by verb.

Request  `{"v": 1, "args": {...}}`, headers Si-Request-Id / Si-Timeout-Ms.
Reply    JSON `{"ok": true, "result": ...}` or `{"ok": false, "status": 400..599, "error": "<legacy text>"}`; the thumbnail is a binary reply
         with headers Si-Content-Type, Si-Status and Si-Header-<Name> (copied to HTTP headers by probe-gateway).
Handler semantics equal `app.py`: ValueError / OSError / RuntimeError / KeyError / TypeError -> 400 with `str(exc)`, anything else -> 500.
"""
from __future__ import annotations

import json
import time
from typing import Any, Callable

from streamscope import history

from .bus import CommandReply
from .log import log

VERB_TIMEOUT_S = {  # defaults when Si-Timeout-Ms is absent (schema "timeout_s")
    "thumbnail": 5.0, "pidstats": 10.0, "capture": 70.0, "record_start": 70.0, "record_stop": 70.0, "trigger_arm": 10.0,
    "trigger_disarm": 10.0, "bitrate_history": 10.0, "srt_report": 10.0, "clear_history": 10.0, "in_use": 2.0, "state": 2.0,
    "group_start": 70.0, "group_stop": 70.0, "group_buffer": 70.0, "group_arm": 10.0, "group_disarm": 10.0,        # 1.4.0 (cycle 30)
}
LATE_GRACE_S = 0.5
THUMBNAIL_HEADROOM = 8 * 1024
IN_USE_TEXT = "stop the active recording before deleting it"           # monitor.py delete_capture
USER_ERRORS = (ValueError, OSError, RuntimeError, KeyError, TypeError)


def _dumps(doc: dict[str, Any]) -> bytes:
    return json.dumps(doc, separators=(",", ":"), default=str).encode()


def ok(result: Any) -> CommandReply:
    return CommandReply(_dumps({"ok": True, "result": result}))


def fail(status: int, error: str) -> CommandReply:
    return CommandReply(_dumps({"ok": False, "status": status, "error": error}))


def _header(headers: dict[str, str], name: str) -> str | None:
    wanted = name.lower()
    for key, value in headers.items():
        if key.lower() == wanted:
            return value
    return None


class Commands:
    def __init__(self, manager: Any, worker: Any, source_id: str, state_provider: Callable[[], dict[str, Any]],
                 max_payload: Callable[[], int] = lambda: 1048576, clock: Callable[[], float] = time.time, groups: Any = None) -> None:
        self.groups = groups                                 # 1.4.0: probe_worker.groups.Groups (None in tests that do not need it)
        self.manager, self.worker, self.source_id = manager, worker, source_id
        self.state_provider, self.max_payload, self.clock = state_provider, max_payload, clock
        self.late = 0
        self.handlers: dict[str, Callable[[dict[str, Any]], CommandReply]] = {
            "thumbnail": self._thumbnail, "pidstats": self._pidstats, "capture": self._capture, "record_start": self._record_start,
            "record_stop": self._record_stop, "trigger_arm": self._trigger_arm, "trigger_disarm": self._trigger_disarm,
            "bitrate_history": self._bitrate_history, "srt_report": self._srt_report, "clear_history": self._clear_history,
            "in_use": self._in_use, "state": self._state,
            "group_start": self._group_start, "group_stop": self._group_stop, "group_buffer": self._group_buffer,
            "group_arm": self._group_arm, "group_disarm": self._group_disarm,
        }

    # ------------------------------------------------------------------ dispatch
    def __call__(self, subject: str, payload: bytes, headers: dict[str, str]) -> CommandReply | None:
        started = self.clock()
        verb = subject.rsplit(".", 1)[-1]
        try:
            doc = json.loads(payload or b"")
        except ValueError:
            return fail(400, "invalid probe command")
        if not (isinstance(doc, dict) and set(doc) == {"v", "args"} and doc["v"] == 1 and type(doc["args"]) is dict):
            return fail(400, "invalid probe command")
        handler = self.handlers.get(verb)
        if handler is None:
            return fail(404, "unknown probe command")
        try:
            timeout_ms = float(_header(headers, "Si-Timeout-Ms") or "")
            timeout_s = timeout_ms / 1000.0
        except ValueError:
            timeout_s = VERB_TIMEOUT_S[verb]
        deadline = started + timeout_s
        try:
            reply = handler(doc["args"])
        except USER_ERRORS as exc:
            reply = fail(400, str(exc))
        except Exception as exc:                            # noqa: BLE001
            log("cmd.crash", level="error", verb=verb, error=type(exc).__name__)
            reply = fail(500, "internal error")
        if self.clock() > deadline + LATE_GRACE_S:
            self.late += 1
            log("cmd.late", level="warning", verb=verb, request=_header(headers, "Si-Request-Id") or "")
            return None                                     # the gateway has answered 400 "receiver command timed out" already
        return reply

    # ------------------------------------------------------------------ verbs
    def _thumbnail(self, args: dict[str, Any]) -> CommandReply:
        profile, image = self.manager.thumbnail(self.source_id)
        if image:
            if len(image) > self.max_payload() - THUMBNAIL_HEADROOM:
                return fail(500, "thumbnail too large")
            age = profile.get("age_s", 0) or 0                # app.py: X-Thumbnail-Age / -Program / -PID
            return CommandReply(bytes(image), {
                "Si-Content-Type": "image/jpeg", "Si-Status": "200",
                "Si-Header-X-Thumbnail-Age": str(age),
                "Si-Header-X-Thumbnail-Program": str(profile.get("program", "")),
                "Si-Header-X-Thumbnail-PID": str(profile.get("pid", "")),
            })
        return ok(profile)

    def _pidstats(self, args: dict[str, Any]) -> CommandReply:
        seconds = max(10, min(int(args.get("seconds", 900)), 3600))
        return ok(self.manager.pid_stats(self.source_id, seconds))

    def _capture(self, args: dict[str, Any]) -> CommandReply:
        path = self.manager.capture_buffer(self.source_id, args.get("meta"))
        analysis_id = None
        if args.get("analyze", True):
            try:
                analysis_id = self.manager.analyze_async(path)
            except OSError as exc:                          # ts-analysis down: the capture still succeeds (design 4, gate F3)
                self.manager.analysis_failures += 1
                log("analysis.failed", level="warning", error=type(exc).__name__)
        return ok({"path": str(path), "analysis_id": analysis_id})

    def _record_start(self, args: dict[str, Any]) -> CommandReply:
        duration = args.get("duration_s")
        return ok(self.manager.start_recording(self.source_id, float(duration) if duration else None,
                                               bool(args.get("include_buffer", False)), bool(args.get("analyze", True)), args.get("meta")))

    def _record_stop(self, args: dict[str, Any]) -> CommandReply:
        return ok(self.manager.stop_recording(self.source_id))

    def _trigger_arm(self, args: dict[str, Any]) -> CommandReply:
        spec = args["spec"]
        if not isinstance(spec, dict):
            raise TypeError("spec must be an object")
        return ok(self.manager.arm_trigger(self.source_id, spec))

    def _trigger_disarm(self, args: dict[str, Any]) -> CommandReply:
        return ok(self.manager.disarm_trigger(self.source_id))

    def _bitrate_history(self, args: dict[str, Any]) -> CommandReply:
        live = self.worker.bitrate_history(int(args.get("seconds", 900)))
        step = int(args.get("step") or 0)
        # The Timeline asks for buckets: an hour of 1 s samples of many PIDs does not fit one NATS message.
        return ok(history.condense_live(live, step) if step > 1 else live)

    def _srt_report(self, args: dict[str, Any]) -> CommandReply:
        return ok(self.worker.srt_report())

    def _clear_history(self, args: dict[str, Any]) -> CommandReply:
        self.worker.clear_history()                          # live history and alarm rate limits; a probe holds no tables
        return ok({"deleted": {}})

    def _in_use(self, args: dict[str, Any]) -> CommandReply:
        path = args["path"]
        if not isinstance(path, str):
            raise TypeError("path must be text")
        if self.worker.capture_in_use(path):
            return ok({"in_use": True, "reason": IN_USE_TEXT})
        return ok({"in_use": False, "reason": ""})

    def _state(self, args: dict[str, Any]) -> CommandReply:
        return ok(self.state_provider())

    # ------------------------------------------------------------------ cycle 30 group verbs (1.4.0)
    # Every reply carries `probe_time` (this pod's wall clock when the command finished): the gateway estimates the clock offset
    # as `probe_time - (send + reply) / 2` and stores it as `clock_offset_ms` (design 3.3).
    def _stamped(self, result: Any, key: str | None = None) -> dict[str, Any]:
        """A dict result is returned flat plus probe_time; anything else goes under `key`."""
        if isinstance(result, dict) and key is None:
            return {**result, "probe_time": self.clock()}
        return {key or "result": result, "probe_time": self.clock()}

    @staticmethod
    def _spec(args: dict[str, Any]) -> dict[str, Any]:
        spec = args["spec"]
        if not isinstance(spec, dict):
            raise TypeError("spec must be an object")
        return spec

    def _group_start(self, args: dict[str, Any]) -> CommandReply:
        spec = self._spec(args)
        result = self.manager.group_member_start(self.source_id, spec)
        if self.groups is not None:
            self.groups.track((result.get("group") if isinstance(result, dict) else None) or spec["group"], "recording")
        return ok(self._stamped(result))

    def _group_buffer(self, args: dict[str, Any]) -> CommandReply:
        if "discard" in args:                               # rollback of a partly saved group snapshot: delete that file
            path = args["discard"]
            if not isinstance(path, str):
                raise TypeError("discard must be a path")
            return ok(self._stamped(self.manager.delete_capture(path)))
        spec = self._spec(args)
        result = dict(self.manager.group_member_buffer(self.source_id, spec))
        analysis_id = None
        if spec.get("analyze", True):
            try:
                analysis_id = self.manager.analyze_async(result["path"])
            except OSError as exc:                          # as `capture`: the snapshot succeeds without an analysis
                self.manager.analysis_failures += 1
                log("analysis.failed", level="warning", error=type(exc).__name__)
        result["analysis_id"] = analysis_id
        return ok(self._stamped(result))

    def _group_arm(self, args: dict[str, Any]) -> CommandReply:
        spec = self._spec(args)
        trigger = self.manager.group_member_arm(self.source_id, spec)
        if self.groups is not None:
            self.groups.track(spec["group"], "armed", rearm=bool((spec.get("trigger") or {}).get("rearm")))
        return ok(self._stamped(trigger, "trigger"))

    def _group_stop(self, args: dict[str, Any]) -> CommandReply:
        """`{stop_at?, reason?, delete?, group_id?}`: this member only (the gateway's rollback of a failed start, and a fallback).
        The whole-group stop is the `.stop` request on si.v1.capture.group.<gid> (probe_worker.groups)."""
        gid = args.get("group_id")
        if gid is not None:
            recording = (self.state_provider() or {}).get("recording")
            group = recording.get("group") if isinstance(recording, dict) else None
            if not (isinstance(group, dict) and group.get("id") == gid):
                return fail(404, f"no running group {gid}")
        stop_at, reason = args.get("stop_at"), args.get("reason")
        result = self.manager.group_member_stop(self.source_id, float(stop_at) if stop_at is not None else None,
                                                str(reason) if reason is not None else None, bool(args.get("delete", False)))
        if args.get("delete") and self.groups is not None and gid:
            self.groups.forget(gid)
        return ok(self._stamped(result))

    def _group_disarm(self, args: dict[str, Any]) -> CommandReply:
        trigger = self.manager.group_member_disarm(self.source_id, args.get("group_id"))
        return ok(self._stamped(trigger, "trigger"))
