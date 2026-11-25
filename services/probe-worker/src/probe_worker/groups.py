"""Capture groups on the cluster side (cycle 30, design 3.4 and 5.4/5.5): the probe holds ONE member of a group and talks to its siblings
over core NATS subjects `si.v1.capture.group.<gid>.<verb>` (never JetStream).

| subject            | kind     | sender                 | receivers          | payload |
|--------------------|----------|------------------------|--------------------|---------|
| `.stop`            | request  | probe-gateway          | every member       | `{t1?, margin_s?}`; each member replies with its finished state |
| `.disarm`          | request  | probe-gateway          | every member       | `{}`; each member replies |
| `.fired`           | publish  | a watching member      | the other members  | `{member, index, by, T, reason, pre_s, post_s, rearm}` |
| `.ended`           | publish  | a member               | the other members  | `{member, index, reason, early, final}` |
| `.alive`           | publish  | each member, every 5 s | the other members  | `{member, index, state}` |

A member subscribes (`si.v1.capture.group.<gid>.*`) when `group_start` / `group_arm` succeeds and unsubscribes `LINGER_S` after it ended
(so a late `.stop` still gets an answer). Everything the monolith coordinator does with worker events and snapshots is done here with
messages: fire fan-out, the failure policy (`stop_all` / `continue`), the 20 s sibling liveness, the "main stream's trigger ended" disarm.
The group state machine itself is the unmodified streamscope member functions (`ProbeManager.group_member_*`).
"""
from __future__ import annotations

import json
import threading
import time
from typing import Any, Callable

from streamscope import capturegroup

from .bus import CommandReply
from .commands import fail, ok
from .log import log

GRACE_S = 5.0          # after registration a missing recording/trigger is not yet "ended" (snapshot lag), as the monolith's 3 s
LINGER_S = 60.0        # an ended member keeps answering `.stop` / `.disarm` this long
CHECK_S = 1.0
SUBJECT_PREFIX = "si.v1.capture.group."


def subject(gid: str, verb: str) -> str:
    return f"{SUBJECT_PREFIX}{gid}.{verb}"


def _dumps(doc: dict[str, Any]) -> bytes:
    return json.dumps(doc, separators=(",", ":"), default=str).encode()


class Groups:
    def __init__(self, source_id: str, manager: Any, bus: Any, clock: Callable[[], float] = time.time) -> None:
        self.source_id, self.manager, self.bus, self.clock = source_id, manager, bus, clock
        self.lock = threading.RLock()
        self.members: dict[str, dict[str, Any]] = {}
        self._checked = 0.0
        self.published = 0
        self.cascades = 0

    # ------------------------------------------------------------------ registration (command pool thread)
    def _worker_state(self) -> dict[str, Any]:
        try:
            return self.manager.workers[self.source_id].state() or {}
        except Exception:                                   # noqa: BLE001
            return {}

    def track(self, group: dict[str, Any], state: str, rearm: bool = False) -> None:
        """A member recording or trigger of `group` started on this probe: subscribe and begin the heartbeat bookkeeping."""
        gid = group["id"]
        now = self.clock()
        siblings = [str(s) for s in (group.get("siblings") or [])]
        entry = {
            "gid": gid, "index": int(group.get("index", 0)), "size": int(group.get("size") or len(siblings) or 1),
            "mode": group.get("mode"), "watch": group.get("watch") or "main", "on_member_stop": group.get("on_member_stop") or "stop_all",
            "label": group.get("label") or "", "labels": list(group.get("labels") or []), "siblings": siblings, "rearm": bool(rearm),
            "state": state, "since": now, "seen": {s: now for s in siblings if s != self.source_id}, "ended": None, "ended_at": None,
            "disarmed": False, "cascaded": False, "subscribed": False,
            "restarts": self._worker_state().get("receiver_restarts", 0),
        }
        with self.lock:
            self.members[gid] = entry
        self._subscribe(entry)

    def forget(self, gid: str) -> None:
        with self.lock:
            entry = self.members.pop(gid, None)
        if entry is not None and entry["subscribed"]:
            self.bus.unsubscribe_group(gid)

    def _subscribe(self, entry: dict[str, Any]) -> None:
        try:
            self.bus.subscribe_group(entry["gid"], self.handle)
            entry["subscribed"] = True
        except Exception as exc:                            # noqa: BLE001  (bus down: tick() retries)
            log("group.subscribe_failed", level="warning", error=type(exc).__name__)

    def close(self) -> None:
        with self.lock:
            ids = list(self.members)
        for gid in ids:
            self.forget(gid)

    def snapshot(self) -> dict[str, dict[str, Any]]:
        """Diagnostics and tests: group id -> {index, state, ended, siblings seen}."""
        with self.lock:
            return {g: {"index": e["index"], "state": e["state"], "ended": e["ended"], "subscribed": e["subscribed"],
                        "seen": sorted(e["seen"])} for g, e in self.members.items()}

    # ------------------------------------------------------------------ publishing (never blocks)
    def _publish(self, entry: dict[str, Any], verb: str, doc: dict[str, Any]) -> None:
        body = {"member": self.source_id, "index": entry["index"], **doc}
        if self.bus.publish_core(subject(entry["gid"], verb), _dumps(body)):
            self.published += 1

    def on_event(self, kind: str, info: dict[str, Any]) -> None:
        """ProcessWorker.on_group_event (the supervisor thread: never block). kind: group_heartbeat | group_fired | group_ended."""
        group = info.get("group") or {}
        entry = self.members.get(group.get("id"))
        if entry is None:
            return
        if kind == "group_heartbeat":
            self._publish(entry, "alive", {"state": info.get("state") or entry["state"]})
        elif kind == "group_fired":
            self._publish(entry, "fired", {"by": self.source_id, "T": info.get("t"), "reason": info.get("reason"),
                                           "pre_s": info.get("pre_s"), "post_s": info.get("post_s"), "rearm": bool(info.get("rearm"))})
        elif kind == "group_ended":
            reason = info.get("reason") or "ended"
            final = not (entry["mode"] == "trigger" and entry["rearm"])      # a re-arming trigger stays armed after one window
            if final:
                self._mark_ended(entry, reason)
            self._publish(entry, "ended", {"reason": reason, "early": bool(info.get("early")), "final": final})

    def _mark_ended(self, entry: dict[str, Any], reason: str) -> None:
        if entry["ended"] is None:
            entry["ended"], entry["ended_at"] = reason, self.clock()

    # ------------------------------------------------------------------ incoming (command pool thread)
    def handle(self, subj: str, payload: bytes, headers: dict[str, str]) -> CommandReply | None:
        parts = subj.split(".")
        if len(parts) != 6 or subj[:len(SUBJECT_PREFIX)] != SUBJECT_PREFIX:
            return None
        gid, verb = parts[4], parts[5]
        entry = self.members.get(gid)
        try:
            doc = json.loads(payload or b"{}")
        except ValueError:
            doc = None
        if not isinstance(doc, dict):
            return fail(400, "invalid group message") if verb in ("stop", "disarm") else None
        if entry is None:
            return fail(404, f"no running group {gid}") if verb in ("stop", "disarm") else None
        if verb in ("alive", "fired", "ended") and doc.get("member") == self.source_id:
            return None                                      # our own publish echoed back
        if verb == "stop":
            return self._stop(entry, doc)
        if verb == "disarm":
            return self._disarm(entry, doc)
        if verb == "alive":
            if isinstance(doc.get("member"), str) and doc["member"] in entry["seen"]:
                entry["seen"][doc["member"]] = self.clock()
        elif verb == "fired":
            self._on_fired(entry, doc)
        elif verb == "ended":
            self._on_ended(entry, doc)
        return None

    def _row(self, entry: dict[str, Any], state: str, result: Any, **extra: Any) -> dict[str, Any]:
        """Flat row (probe-gateway WP4 contract): member identity + state + the stop info (name, bytes, reason, analysis_id ...)."""
        info = {k: v for k, v in (result or {}).items() if k not in ("group", "measured")}
        return {**info, "stream_id": self.source_id, "index": entry["index"], "size": entry["size"], "label": entry["label"],
                "siblings": entry["siblings"], "labels": entry["labels"], "state": state, **extra, "probe_time": self.clock()}

    def _stop(self, entry: dict[str, Any], doc: dict[str, Any]) -> CommandReply:
        gid = entry["gid"]
        recording = capturegroup.group_of(self._worker_state().get("recording"))
        if recording and recording["id"] == gid:
            t1 = doc.get("t1")
            if t1 is None:
                margin = doc.get("margin_s")
                t1 = capturegroup.stop_plan(self.clock(), float(margin) if margin is not None else capturegroup.stop_margin(self.manager.settings))
            try:
                result = self.manager.group_member_stop(self.source_id, stop_at=float(t1), reason=str(doc.get("reason") or "stopped manually"))
                return ok(self._row(entry, "stopped", result))
            except (ValueError, OSError) as exc:
                return ok(self._row(entry, "not recording", None, error=str(exc)))
        last = self._worker_state().get("last_recording")
        last_group = capturegroup.group_of(last)
        return ok(self._row(entry, "not recording", last if last_group and last_group["id"] == gid else None))

    def _disarm(self, entry: dict[str, Any], doc: dict[str, Any]) -> CommandReply:
        gid = entry["gid"]
        armed = capturegroup.group_of(self._worker_state().get("trigger"))
        if not (armed and armed["id"] == gid):
            return ok(self._row(entry, "not armed", None))
        try:
            self.manager.group_member_disarm(self.source_id, gid)
        except (ValueError, OSError) as exc:
            return ok(self._row(entry, "not armed", None, error=str(exc)))
        entry["disarmed"] = True
        return ok(self._row(entry, "disarmed", None))

    def _on_fired(self, entry: dict[str, Any], doc: dict[str, Any]) -> None:
        if entry["ended"] is not None:
            return
        if entry["watch"] == "main" and int(doc.get("index", 0) or 0) != 0:
            return                                           # followers never decide in watch=main
        try:
            self.manager.group_member_fire(self.source_id, {
                "t": float(doc["T"]), "reason": doc.get("reason") or "trigger", "pre_s": float(doc.get("pre_s") or 0),
                "post_s": float(doc.get("post_s") or 0), "rearm": bool(doc.get("rearm")), "group_id": entry["gid"]})
        except (ValueError, OSError, KeyError, TypeError) as exc:
            log("group.fire_refused", level="warning", group=entry["gid"], error=type(exc).__name__)

    def _on_ended(self, entry: dict[str, Any], doc: dict[str, Any]) -> None:
        member = str(doc.get("member"))
        final = bool(doc.get("final", True))
        if final:
            entry["seen"].pop(member, None)
        self._sibling_ended(entry, member, int(doc.get("index", 0) or 0), str(doc.get("reason") or "ended"), bool(doc.get("early")), final)

    def _sibling_ended(self, entry: dict[str, Any], member: str, index: int, reason: str, early: bool, final: bool) -> None:
        if entry["ended"] is not None:
            return
        if early and entry["on_member_stop"] == "stop_all" and not entry["cascaded"]:
            entry["cascaded"] = True
            self.cascades += 1
            labels = entry["labels"]
            name = (labels[index] if index < len(labels) else "") or member
            t1 = capturegroup.stop_plan(self.clock(), capturegroup.stop_margin(self.manager.settings))
            try:
                self.manager.group_member_stop(self.source_id, stop_at=t1, reason=capturegroup.cascade_reason(name, reason))
            except (ValueError, OSError):
                pass                                         # not recording (still armed): nothing to stop
        if final and entry["mode"] == "trigger" and entry["watch"] == "main" and index == 0:
            self._disarm_follower(entry, reason)

    def _disarm_follower(self, entry: dict[str, Any], reason: str) -> None:
        try:
            self.manager.group_member_disarm(self.source_id, entry["gid"])
            entry["disarmed"] = True
            log("group.follower_disarmed", group=entry["gid"], reason=reason[:60])
        except (ValueError, OSError):
            pass

    # ------------------------------------------------------------------ periodic (Runtime.tick, state loop thread)
    def tick(self) -> None:
        now = self.clock()
        if now - self._checked < CHECK_S:
            return
        self._checked = now
        with self.lock:
            entries = list(self.members.values())
        for entry in entries:
            if not entry["subscribed"]:
                self._subscribe(entry)
            if entry["ended"] is not None:
                if now - (entry["ended_at"] or now) > LINGER_S:
                    self.forget(entry["gid"])
                continue
            self._check_own(entry, now)
            if entry["ended"] is not None:
                continue
            for sibling in capturegroup.liveness(entry["seen"], now):       # 3.4: no heartbeat for 20 s = ended early
                entry["seen"].pop(sibling, None)
                siblings = entry["siblings"]
                index = siblings.index(sibling) if sibling in siblings else 0
                self._sibling_ended(entry, sibling, index, "stopped responding", True, True)
                if entry["ended"] is not None:
                    break

    def _check_own(self, entry: dict[str, Any], now: float) -> None:
        """Our own recording/trigger vanished without a `group_ended` event (lost event, disarm, receiver restart)."""
        if now - entry["since"] < GRACE_S:
            return
        state = self._worker_state()
        gid = entry["gid"]
        for key in ("recording", "trigger"):
            group = capturegroup.group_of(state.get(key))
            if group and group["id"] == gid:
                return
        last = state.get("last_recording")
        last_group = capturegroup.group_of(last)
        if last_group and last_group["id"] == gid:                        # the group_ended event was lost
            reason = last.get("reason") or "ended"
            self._mark_ended(entry, reason)
            self._publish(entry, "ended", {"reason": reason, "early": capturegroup.is_early_end(reason), "final": True})
            return
        if not entry["disarmed"] and state.get("receiver_restarts", 0) != entry["restarts"]:
            self._mark_ended(entry, "receiver restarted")
            self._publish(entry, "ended", {"reason": "receiver restarted", "early": True, "final": True})
            return
        self._mark_ended(entry, "disarmed" if entry["state"] == "armed" else "ended")      # disarmed or stopped by the old verbs: silent
        self._publish(entry, "ended", {"reason": entry["ended"], "early": False, "final": True})
