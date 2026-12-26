"""The supervisor process (PID 2 under tini): wires the unmodified `ProcessWorker` to the NATS seams (design 2.1, 9.4).

Threads: main (state loop, signals), the legacy `ProcessWorker` thread, the bus loop, the command pool, the watchdog, and two short-lived
helpers (restart detection, command subscription). Reception never depends on NATS: the worker starts before the bus is connected.
"""
from __future__ import annotations

import json
import os
import signal
import threading
import time
from pathlib import Path
from typing import Any, Callable

from streamscope import service_info
from streamscope.monitor import MonitorManager, StreamConfig, record_content_changes
from streamscope.receiver import ProcessWorker

from . import cgroup, child
from .bus import Bus
from .clients import AnalysisClient, CatalogClient
from .commands import Commands
from .config import ProbeConfig
from .control import Control, ctl_subject
from .groups import Groups
from .log import log
from .manager import ProbeManager
from .restart import container_restart, pod_replaced, record_exit, restart_message
from .store import Identity, ProbeStore, SafeMeta
from .testinput import PacerSupervisor
from .watchdog import Watchdog

KV_MAX_BYTES = 64 * 1024
DUPLICATE_RETRY_S = 30.0
TRUNCATE_METRICS = ("pid_packets", "pes_timing")
DETAIL_MAX_BYTES = 900 * 1024      # below the NATS default max_payload (1 MiB)
ESSENTIAL_STATE = ("id", "name", "url", "status", "error", "pod", "pod_uid", "node", "boot", "cr_name", "shadow", "active", "published_at", "engine_hint",
                   "receiver_restarts", "receiver_pid", "snapshot_age_s", "service", "service_info", "content", "passphrase_set", "publisher_drops", "probe_meta_failures", "analysis_failures", "cgroup", "detail")
ACTIVE_FILE_POLL_S = 10.0


def cmd_pattern(source_id: str) -> str:
    return f"si.v1.probe.cmd.{source_id}.*"


class Runtime:
    def __init__(self, cfg: ProbeConfig, bus: Bus | None = None, clock: Callable[[], float] = time.time) -> None:
        self.cfg, self.clock = cfg, clock
        s = cfg.settings
        self.bus = bus or Bus(s.nats_url, name=f"probe-{cfg.cr_name}")
        from_file = s.active_from_file()                    # 1.1.0: the pod annotation (downward API) wins over the PROBE_ACTIVE default
        self.ident = Identity(source_id=cfg.source_id, cr_name=cfg.cr_name, pod=s.pod_name, node=s.node_name, pod_uid=s.pod_uid,
                              version=s.version, shadow=s.shadow, active=s.active if from_file is None else from_file)
        self.control = Control(s.pod_uid, self.apply_active)
        self._active_lock = threading.Lock()
        self._active_file_checked = 0.0
        self._content_file_checked = 0.0
        self._content_keys: dict[str, tuple[set[str], set[str]]] = {}     # 2.4.0: (seen, recorded) differences
        self._compared_at = 0.0
        self.store = ProbeStore(self.bus, self.ident, CatalogClient(s.catalog_url) if s.catalog_url else None)
        self.stop_event = threading.Event()
        self.stopped = False
        self.worker: ProcessWorker | None = None
        self.manager: ProbeManager | None = None
        self.commands: Commands | None = None
        self.groups: Groups | None = None
        self.watchdog: Watchdog | None = None
        self.pacer: PacerSupervisor | None = None
        self._last_signature: tuple | None = None
        self._last_state_at = 0.0
        self._helpers: list[threading.Thread] = []

    # ------------------------------------------------------------------ start
    def start(self) -> None:
        cfg, s = self.cfg, self.cfg.settings
        os.environ["PROBE_RING_BUFFER"] = cfg.ring_buffer
        os.environ["PROBE_RING_DIR"] = s.ring_dir
        os.environ["PROBE_BIND_GROUP_ADDRESS"] = "1" if cfg.bind_group_address else "0"
        child.install()
        restart_note = container_restart(s.run_dir)
        stream = StreamConfig(**cfg.legacy)
        self.worker = ProcessWorker(stream, self.store, Path(s.capture_dir), s.child_settings(), None, s.thumbnail_slots)
        self.manager = ProbeManager(cfg.public(), self.worker, SafeMeta(self.store), AnalysisClient(s.ts_analysis_url) if s.ts_analysis_url else None,
                                    capture_dir=s.capture_dir)
        self.worker.on_recording_done = self.manager.on_recording_done
        content = s.content_from_file()                                                  # 2.4.0: black, frozen, silent
        if content is not None:
            self.worker.set_content(content)
        self.groups = Groups(cfg.source_id, self.manager, self.bus, self.clock)           # 1.4.0 cycle 30: capture groups
        self.worker.on_group_event = self.groups.on_event
        self.store.status_provider = lambda: (self.worker.snapshot or {}).get("status", "unknown")
        self.commands = Commands(self.manager, self.worker, cfg.source_id, self.state_value, lambda: self.bus.max_payload,
                                 groups=self.groups)
        if cfg.test_input is not None:                       # 1.2.0 gated file:// input: the pacer first, so the receiver finds a stream
            self.pacer = PacerSupervisor(cfg.test_input)
            self.pacer.start()
        self.worker.start()                                  # receiving starts before NATS is reachable
        self.bus.start()
        self.watchdog = Watchdog(s.run_dir, {"supervisor": self._check_supervisor, "bus": self._check_bus}, stall_s=s.watchdog_stall_s)
        self.watchdog.start()
        self._spawn(self._detect_restart, "restart-detect", restart_note)
        self._spawn(self._subscribe_control, "ctl-subscribe")
        if self.ident.active:
            self._spawn(self._subscribe_commands, "cmd-subscribe")      # keep last: tests (and operators) look at _helpers[-1]
        log("probe.started", version=s.version, shadow=s.shadow, active=self.ident.active, ring=cfg.ring_buffer, bind_group=cfg.bind_group_address)

    def _spawn(self, fn: Callable[..., None], name: str, *args: Any) -> None:
        thread = threading.Thread(target=fn, args=args, name=name, daemon=True)
        thread.start()
        self._helpers.append(thread)

    # ------------------------------------------------------------------ watchdog checks
    def _check_supervisor(self) -> str | None:
        worker = self.worker
        if self.stop_event.is_set() or worker is None:
            return None
        if not worker.is_alive():
            return "supervisor thread is not running"
        with worker.lock:
            snapshot = dict(worker.snapshot)
        age = time.time() - snapshot.get("snapshot_at", time.time())
        if snapshot.get("status") == "running" and age > 5:
            return f"receiver snapshot is {int(age)} s old"
        return None

    def _check_bus(self) -> str | None:
        if time.monotonic() - self.bus.tick > 10:
            return "NATS loop is not ticking"
        return None

    # ------------------------------------------------------------------ RECEIVER_RESTART for container restarts and replaced pods
    def _detect_restart(self, container_note: str | None) -> None:
        message = container_note
        if message is None and self.bus.wait_connected(5.0):
            raw = self.bus.kv_get(self.cfg.settings.kv_bucket, self.cfg.cr_name)
            previous = None
            if raw:
                try:
                    previous = json.loads(raw)
                except ValueError:
                    previous = None
            message = pod_replaced(previous, self.clock(), self.ident.pod_uid, self.ident.boot)
        if message:
            self.store.alarm(self.cfg.source_id, 1, "RECEIVER_RESTART", message)
            log("restart.detected")

    # ------------------------------------------------------------------ command subscription (active probe only)
    def _subscribe_commands(self) -> None:
        subject = f"si.v1.probe.cmd.{self.cfg.source_id}.state"
        ask = b'{"v":1,"args":{}}'
        while not self.stop_event.is_set():
            if not self.bus.connected:
                self.stop_event.wait(0.2)
                continue
            if not self.ident.active:                        # 1.1.0: told to stand down while we were waiting
                return
            if self.bus.has_responder(subject, ask):
                log("cmd.duplicate_responder", level="error")
                self.stop_event.wait(DUPLICATE_RETRY_S)
                continue
            self.bus.subscribe_commands(cmd_pattern(self.cfg.source_id), self.commands)
            log("cmd.subscribed")
            return

    # ------------------------------------------------------------------ control: set_active (1.1.0)
    def _subscribe_control(self) -> None:
        if not self.cfg.settings.pod_uid:
            return                                           # not running as a pod (tests, local run): nothing addresses us
        while not self.stop_event.is_set():
            if self.bus.connected:
                self.bus.subscribe_control(ctl_subject(self.cfg.settings.pod_uid), self.control)
                log("ctl.subscribed")
                return
            self.stop_event.wait(0.2)

    def apply_active(self, active: bool, epoch: int = 0) -> None:
        """Move the `active` flag of this pod: only the active pod subscribes to command subjects and publishes alarms / SCTE-35.
        Idempotent; safe to call from the control handler thread, the state loop (annotation backstop) and tests."""
        with self._active_lock:
            if active == self.ident.active:
                return
            self.ident.active = active
            if active:
                try:
                    if self.bus.connected:
                        self.bus.subscribe_commands(cmd_pattern(self.cfg.source_id), self.commands)   # no duplicate-responder probe: the old pod answers until told otherwise
                except Exception as exc:                     # noqa: BLE001
                    log("cmd.subscribe_failed", level="error", error=type(exc).__name__)
            else:
                self.bus.unsubscribe_commands()
                if self.groups is not None:
                    self.groups.close()                      # a stand-by answers no group requests either
        self._last_signature = None                         # publish the new `active` at once
        log("probe.active", active=active)

    def _check_content_file(self) -> None:
        """Follow the content annotation (the kubelet brings a change within about a minute)."""
        now = time.monotonic()
        if now - self._content_file_checked < ACTIVE_FILE_POLL_S:
            return
        self._content_file_checked = now
        wanted = self.cfg.settings.content_from_file()
        if wanted is not None and wanted != self.worker.settings.get("content"):
            self.worker.set_content(wanted)
            log("content.changed", enabled=wanted["enabled"], blocked=bool(wanted["blocked"]))

    def _check_expected_content(self) -> None:
        """One CONTENT_CHANGED record per change from the saved expected content, as the single application writes it (the
        messages come from notification-service, which compares for itself). A stand-by probe compares too: its record is not
        published, so it does not repeat the record when it becomes active."""
        now = time.monotonic()
        if now - self._compared_at < MonitorManager.CONTENT_CHECK_S:
            return
        self._compared_at = now
        item = {**self.worker.state(), "id": self.cfg.source_id}
        service_info.attach(item, self.cfg.settings.expected_from_file())
        record_content_changes(self._content_keys, [item], self.store, self.clock())

    def _check_active_file(self) -> None:
        """Backstop for a lost control message: while no set_active has ever arrived, follow the annotation file. Once the operator has
        spoken on the control subject the file may lag behind the verb (kubelet sync), so it is ignored from then on."""
        now = time.monotonic()
        if self.control.epoch >= 0 or now - self._active_file_checked < ACTIVE_FILE_POLL_S:
            return
        self._active_file_checked = now
        wanted = self.cfg.settings.active_from_file()
        if wanted is not None and wanted != self.ident.active:
            self.apply_active(wanted)

    # ------------------------------------------------------------------ state (KV value = one /api/status item + probe fields)
    def state_value(self, stopped: bool = False) -> dict[str, Any]:
        state = self.worker.state() if self.worker else {}
        if stopped:
            state["status"] = "stopped"
        i = self.ident
        state.update({"pod": i.pod, "pod_uid": i.pod_uid, "node": i.node, "boot": i.boot, "cr_name": self.cfg.cr_name, "shadow": i.shadow,
                      "active": i.active, "published_at": self.clock(), "engine_hint": "probe",
                      "publisher_drops": self.bus.drops, "probe_meta_failures": self.store.meta_failures,
                      "analysis_failures": self.manager.analysis_failures if self.manager else 0,
                      "cgroup": cgroup.read(self.cfg.settings.cgroup_root)})
        if self.pacer is not None:
            state["test_pacer"] = self.pacer.state()
        return state

    def encode_state(self, state: dict[str, Any]) -> bytes:
        self._detail = None
        raw = json.dumps(state, separators=(",", ":"), default=str).encode()
        if len(raw) <= KV_MAX_BYTES:
            return raw
        metrics = dict(state.get("metrics") or {})
        for key in TRUNCATE_METRICS:
            metrics.pop(key, None)
        trimmed = {**state, "metrics": metrics, "truncated": True}
        trimmed.pop("pid_names", None)
        detail = self.encode_detail(state)
        if detail is not None:
            # cycle 23 C3: the dropped PID detail goes to KV <detail_bucket>/<cr name>; a reader merges it while its
            # published_at equals the state's (health-service selection).
            self._detail = detail
            trimmed["detail"] = {"bucket": self.cfg.settings.detail_bucket, "key": self.cfg.cr_name,
                                 "published_at": state.get("published_at")}
        raw = json.dumps(trimmed, separators=(",", ":"), default=str).encode()
        if len(raw) > KV_MAX_BYTES:                          # still too big (huge last_recording / error text): keep the contract fields only
            keep = {k: trimmed[k] for k in ESSENTIAL_STATE if k in trimmed}
            raw = json.dumps({**keep, "truncated": True}, separators=(",", ":"), default=str).encode()
        return raw

    def encode_detail(self, state: dict[str, Any]) -> bytes | None:
        """{cr_name, published_at, pid_names, metrics: {pid_packets, pes_timing}} for the detail bucket, or None (off,
        shadow pod, or still over DETAIL_MAX_BYTES without pes_timing)."""
        bucket = self.cfg.settings.detail_bucket
        if not bucket or self.cfg.settings.shadow:
            return None
        metrics = state.get("metrics") or {}
        doc = {"cr_name": self.cfg.cr_name, "published_at": state.get("published_at"), "pid_names": state.get("pid_names"),
               "metrics": {key: metrics[key] for key in TRUNCATE_METRICS if key in metrics}}
        raw = json.dumps(doc, separators=(",", ":"), default=str).encode()
        if len(raw) > DETAIL_MAX_BYTES:
            doc["metrics"].pop("pes_timing", None)
            doc["truncated"] = True
            raw = json.dumps(doc, separators=(",", ":"), default=str).encode()
        return raw if len(raw) <= DETAIL_MAX_BYTES else None

    def publish_state(self, stopped: bool = False) -> None:
        state = self.state_value(stopped)
        self.bus.put_state(self.cfg.settings.kv_bucket, self.cfg.cr_name, self.encode_state(state))
        detail, self._detail = getattr(self, "_detail", None), None
        put_detail = getattr(self.bus, "put_detail", None)
        if detail is not None and put_detail is not None:
            put_detail(self.cfg.settings.detail_bucket, self.cfg.cr_name, detail)
        self._last_state_at = time.monotonic()
        self._last_signature = self._signature(state)

    @staticmethod
    def _signature(state: dict[str, Any]) -> tuple:
        return (state.get("status"), bool(state.get("recording")), bool(state.get("trigger")))

    def tick(self) -> None:
        """One iteration of the state loop: publish every PROBE_STATE_INTERVAL_S and at once on a status/recording/trigger change."""
        worker = self.worker
        if worker is None:
            return
        self._check_active_file()
        self._check_content_file()
        try:
            self._check_expected_content()
        except Exception as exc:                             # noqa: BLE001  (a record must never stop the state loop)
            log("content.compare_failed", level="error", error=type(exc).__name__)
        if self.groups is not None:
            try:
                self.groups.tick()
            except Exception as exc:                         # noqa: BLE001  (group bookkeeping must never stop the state loop)
                log("group.tick_failed", level="error", error=type(exc).__name__)
        with worker.lock:
            snapshot = worker.snapshot
            signature = (snapshot.get("status"), bool(snapshot.get("recording")), bool(snapshot.get("trigger")))
        if signature != self._last_signature or time.monotonic() - self._last_state_at >= self.cfg.settings.state_interval_s:
            self.publish_state()

    # ------------------------------------------------------------------ run / stop
    def run(self) -> int:
        def on_signal(signum: int, _frame: Any) -> None:
            log("probe.signal", signal=signum)
            record_exit(self.cfg.settings.run_dir, f"signal {signum}")
            self.stop_event.set()

        signal.signal(signal.SIGTERM, on_signal)
        signal.signal(signal.SIGINT, on_signal)
        self.start()
        while not self.stop_event.wait(0.25):
            self.tick()
        self.stop()
        return 0

    def stop(self) -> None:
        """Graceful stop (design 9.4): stop the receiver (a running recording is finished and flushed), publish `stopped`, drain."""
        if self.stopped:
            return
        self.stopped = True
        self.stop_event.set()
        if self.watchdog:
            self.watchdog.stop()
        try:
            self.bus.unsubscribe_commands()
            if self.groups is not None:
                self.groups.close()
        except Exception:                                    # noqa: BLE001
            pass
        if self.worker is not None:
            self.worker.stop()
            self.worker.join(timeout=20)
        if self.pacer is not None:
            self.pacer.stop()
        self.publish_state(stopped=True)
        self.bus.stop(drain_s=20.0)
        log("probe.stopped")
