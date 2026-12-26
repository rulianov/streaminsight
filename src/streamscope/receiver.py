from __future__ import annotations

import multiprocessing
import fcntl
import os
import queue
import signal
import threading
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

from . import capturegroup, content_check
from .service_state import ServiceTracker, second_flags


class ThumbnailSlots:
    def __init__(self, directory: Path, count: int) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        self.paths = [directory / f"slot-{index}" for index in range(count)]
        self.handle = None

    def acquire(self, blocking=False) -> bool:
        for path in self.paths:
            handle = path.open("a+b")
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.handle = handle
                return True
            except BlockingIOError:
                handle.close()
        return False

    def release(self) -> None:
        if self.handle:
            self.handle.close()
            self.handle = None


class TelemetryStore:
    def __init__(self, events) -> None:
        self.events = events
        self.dropped = 0
        self.dropped_by_kind: dict[str, int] = {}
        self.usage = None

    def emit(self, kind: str, *args, **kwargs) -> None:
        try:
            self.events.put_nowait((kind, args, kwargs))
        except queue.Full:
            self.dropped_by_kind[kind] = self.dropped_by_kind.get(kind, 0) + 1
            # A lost `state` snapshot is superseded by the next one 0.5 s later: only lost metrics, alarms, SCTE-35 and PID rates count.
            if kind != "state":
                self.dropped += 1

    def metric(self, *args, **kwargs) -> None:
        if self.usage is not None:
            stream_id, sample = args
            sample = {
                **sample,
                "receiver_cpu_percent": self.usage.cpu_percent(),
                "receiver_rss_bytes": self.usage.memory_info().rss,
            }
            args = (stream_id, sample)
        self.emit("metric", *args, **kwargs)

    def alarm(self, *args, **kwargs) -> None:
        kwargs["timestamp"] = time.time()
        self.emit("alarm", *args, **kwargs)

    def scte35(self, *args, **kwargs) -> None:
        stream_id, event = args
        self.emit("scte35", stream_id, {"timestamp": time.time(), **event}, **kwargs)

    def pid_metrics(self, *args, **kwargs) -> None:
        self.emit("pid_metrics", *args, **kwargs)

    def tr101290_minute(self, *args, **kwargs) -> None:  # cycle 22: exact TR 101 290 counts per minute
        self.emit("tr101290_minute", *args, **kwargs)


def _public(config) -> dict[str, Any]:
    from .monitor import public_config

    return public_config(asdict(config))


def _receiver_main(
    config: dict[str, Any],
    settings: dict[str, Any],
    control,
    telemetry,
    thumbnail_slots,
) -> None:
    from . import monitor
    import psutil

    os.setsid()
    monitor.SRT_TOOL = settings.get("srt_receiver", "auto")
    if thumbnail_slots is not None:
        monitor.THUMBNAIL_SLOTS = ThumbnailSlots(
            Path(settings["capture_dir"]) / ".thumbnail-slots", thumbnail_slots
        )
    events = queue.Queue(maxsize=256)
    store = TelemetryStore(events)
    store.usage = psutil.Process()

    def publish() -> None:
        try:
            while (event := events.get()) is not None:
                telemetry.send(event)
        except (BrokenPipeError, EOFError, OSError):
            worker.stop()

    worker = monitor.StreamWorker(
        monitor.StreamConfig(**config), store, Path(settings["capture_dir"])
    )
    worker.max_record_bytes = settings.get(
        "max_capture_bytes", monitor.DEFAULT_MAX_RECORD_BYTES
    )
    worker.rcvbuf_requested = settings.get("rcvbuf_bytes", monitor.DEFAULT_RCVBUF_BYTES)
    worker.on_recording_done = lambda path: store.emit("analyze", str(path))
    if settings.get("content") is not None:     # 2.4.0: this host checks picture and sound
        worker.set_content(settings["content"])
    publisher = threading.Thread(target=publish, name="receiver-telemetry", daemon=True)
    publisher.start()
    worker.start()
    usage = psutil.Process()
    published = 0.0
    heartbeat_at = 0.0
    allowed = {
        "capture",
        "start_recording",
        "stop_recording",
        "arm_trigger",
        "disarm_trigger",
        "bitrate_history",
        "pid_stats",
        "srt_report",
        "clear_history",
        "capture_in_use",
        "group_fire",
        "set_content",
    }
    try:
        while True:
            if control.poll(0.1):
                method, args, kwargs = control.recv()
                try:
                    if method == "stop":
                        worker.stop()
                        control.send((True, None))
                        break
                    if method == "thumbnail":
                        result = worker.request_thumbnail(), worker.thumbnail()
                    elif method == "analysis_done":
                        path, analysis_id = args
                        if (
                            worker.last_recording
                            and worker.last_recording["path"] == path
                        ):
                            worker.last_recording["analysis_id"] = analysis_id
                        result = None
                    elif method in allowed:
                        result = getattr(worker, method)(*args, **kwargs)
                    else:
                        raise ValueError("unknown receiver command")
                    control.send((True, result))
                except (ValueError, OSError, RuntimeError) as exc:
                    control.send((False, str(exc)))
            if time.monotonic() - published >= 0.5:
                state = worker.state()
                state["receiver_pid"] = os.getpid()
                state["telemetry_drops"] = store.dropped
                state["snapshot_at"] = time.time()
                state["receiver_cpu_percent"] = usage.cpu_percent()
                state["receiver_rss_bytes"] = usage.memory_info().rss
                store.emit("state", state)
                published = time.monotonic()
            if time.monotonic() - heartbeat_at >= capturegroup.HEARTBEAT_S:
                heartbeat_at = time.monotonic()
                if (beat := worker.group_heartbeat_info()) is not None:
                    store.emit("group_heartbeat", beat)
            if not worker.is_alive():
                store.emit("state", worker.state())
                break
    except (EOFError, BrokenPipeError):
        pass
    finally:
        worker.stop()
        worker.join(timeout=5)
        if worker.last_recorder:
            worker.last_recorder.done.wait(5)
        store.emit("state", worker.state())
        control.close()
        try:
            events.put_nowait(None)
        except queue.Full:
            pass
        publisher.join(timeout=1)
        if not publisher.is_alive():
            telemetry.close()


class ProcessWorker(threading.Thread):
    def __init__(
        self,
        config,
        store,
        capture_dir: Path,
        settings: dict[str, Any],
        on_recording_done,
        thumbnail_slots=None,
    ) -> None:
        super().__init__(name=f"receiver-supervisor-{config.id}", daemon=True)
        self.config = config
        self.store = store
        self.on_recording_done = on_recording_done
        # cycle 30: on_group_event(kind, info) gets group_fired / group_ended / group_heartbeat from the receiver
        self.on_group_event = None
        self.thumbnail_slots = thumbnail_slots
        self.settings = {
            key: settings[key]
            for key in ("rcvbuf_bytes", "max_capture_bytes", "srt_receiver")
            if key in settings
        }
        self.settings["capture_dir"] = str(capture_dir)
        self.lock = threading.RLock()
        self.rpc_lock = threading.RLock()
        self.stop_event = threading.Event()
        self.context = multiprocessing.get_context("spawn")
        self.process = None
        self.control = None
        self.restarts = 0
        self.trigger_meta: dict[str, str] | None = None
        self.described_path: str | None = None
        self.telemetry_error = ""
        self.rpc_active = False
        # time.time() of the last recording/trigger command answered by the receiver: a state snapshot taken before it
        # (in flight on the telemetry pipe) must not bring back the armed trigger or the recording it replaced
        self.control_at = 0.0
        # 2.2.0: set while the receiver cannot run at all (bad interface, port taken). It is restarted for ever, and every
        # new receiver starts a new tracker, so the supervisor keeps the channel "failed" and counts the time itself.
        self.failure: str | None = None
        self.failure_service: ServiceTracker | None = None
        self.failure_at = 0.0
        self.snapshot = {
            **_public(config),
            "status": "starting",
            "recording": None,
            "trigger": None,
            "metrics": {},
        }

    @property
    def recording(self):
        with self.lock:
            return self.snapshot.get("recording")

    @property
    def trigger(self):
        with self.lock:
            return self.snapshot.get("trigger")

    def state(self) -> dict[str, Any]:
        with self.lock:
            result = {
                **self.snapshot,
                "receiver_pid": self.process.pid if self.process else None,
                "receiver_restarts": self.restarts,
                "telemetry_error": self.telemetry_error,
            }
            if self.failure_service is not None and not self.stop_event.is_set():
                result.update(status="failed", error=self.failure, service=self.failure_service.snapshot())
            content = self.settings.get("content")
        if content is not None and (result["status"] != "running" or "content" not in result):
            # no current judgement of this receiver: never "ok" (2.4.0)
            result["content"] = (content_check.state_of("unavailable", content.get("blocked") or content_check.NO_SIGNAL)
                                 if content.get("enabled") else content_check.off_state())
        age = time.time() - result.get("snapshot_at", time.time())
        result["snapshot_age_s"] = round(max(age, 0), 2)
        if age > 5 and result["status"] == "running":
            result["status"] = "unresponsive"
            result["error"] = "Receiver status is stale; reception may be delayed"
        return result

    def _call(self, method, *args, _timeout=70, **kwargs):
        with self.rpc_lock:
            connection = self.control
            if connection is None or not self.process or not self.process.is_alive():
                raise ValueError("receiver is starting or restarting; retry shortly")
            try:
                connection.send((method, args, kwargs))
                self.rpc_active = True
                if not connection.poll(_timeout):
                    self._terminate_group(self.process)
                    raise ValueError("receiver command timed out")
                success, result = connection.recv()
            except (EOFError, BrokenPipeError, OSError) as exc:
                raise ValueError("receiver disconnected; retry shortly") from exc
            finally:
                self.rpc_active = False
            if not success:
                raise ValueError(result)
            return result

    def set_content(self, content: dict[str, Any]) -> None:
        """The picture and sound settings of this input (content_check.worker_settings); a restarted receiver gets them again."""
        with self.lock:
            self.settings = {**self.settings, "content": content}
        try:
            self._call("set_content", content)
        except ValueError:
            pass                                    # starting or restarting: the new receiver reads self.settings

    def stop(self) -> None:
        self.stop_event.set()
        if self.process and self.process.is_alive():
            if not self.rpc_lock.acquire(timeout=2):
                self._terminate_group(self.process)
                return
            try:
                self._call("stop", _timeout=2)
            except ValueError:
                self._terminate_group(self.process)
            finally:
                self.rpc_lock.release()

    def run(self) -> None:
        failures = 0
        while not self.stop_event.is_set():
            parent, child = self.context.Pipe()
            events, sender = self.context.Pipe(duplex=False)
            process = self.context.Process(
                target=_receiver_main,
                args=(
                    asdict(self.config),
                    self.settings,
                    child,
                    sender,
                    self.thumbnail_slots,
                ),
                name=f"input-{self.config.id}",
            )
            self.process, self.control = process, parent
            started = time.monotonic()
            heartbeat = started
            try:
                process.start()
                child.close()
                sender.close()
                while process.is_alive() and not self.stop_event.is_set():
                    self._tick_failed()
                    try:
                        if not events.poll(0.2):
                            if (
                                time.monotonic() - heartbeat > 15
                                and not self.rpc_active
                            ):
                                self.telemetry_error = "Receiver heartbeat timed out"
                                break
                            continue
                        kind, args, kwargs = events.recv()
                    except (EOFError, OSError):
                        break
                    heartbeat = time.monotonic()
                    try:
                        self._event(kind, args, kwargs)
                        if (
                            kind == "state"
                            and args[0].get("receive_loop_age_s", 0) > 15
                        ):
                            self.telemetry_error = "Receive loop stopped making progress for more than 15 seconds"
                            break
                    except Exception as exc:
                        self.telemetry_error = str(exc)
                if self.stop_event.is_set() and process.is_alive():
                    try:
                        self._call("stop", _timeout=2)
                    except ValueError:
                        pass
                    process.join(timeout=5)
            except (OSError, RuntimeError) as exc:
                self.telemetry_error = str(exc)
            finally:
                self.control = None
                parent.close()
                child.close()
                sender.close()
                if process.pid:
                    self._terminate_group(process)
                    process.join(timeout=2)
                try:
                    while events.poll():
                        self._event(*events.recv(), acknowledge=False)
                except (EOFError, OSError):
                    pass
                events.close()
            if not self.stop_event.is_set():
                self.restarts += 1
                failures = 0 if time.monotonic() - started > 60 else failures + 1
                with self.lock:
                    self.snapshot = {
                        **_public(self.config),
                        "status": "restarting",
                        "recording": None,
                        "trigger": None,
                        "metrics": {},
                        "error": f"Receiver exited ({process.exitcode}); {self.telemetry_error or 'unexpected exit'}; restarting. Live counters and buffers reset.",
                    }
                try:
                    self.store.alarm(
                        self.config.id, 1, "RECEIVER_RESTART", self.snapshot["error"]
                    )
                except Exception as exc:
                    self.telemetry_error = str(exc)
                restart_at = time.monotonic() + min(2**failures, 30)
                while not self.stop_event.wait(min(1.0, max(0.0, restart_at - time.monotonic()))):
                    if time.monotonic() >= restart_at:
                        break
                    self._tick_failed()
        with self.lock:
            self.snapshot = {**self.snapshot, "status": "stopped"}

    def _note_failure(self, state: dict[str, Any]) -> None:
        """Called with each state the receiver reports."""
        status = state.get("status")
        if status == "failed":
            with self.lock:
                self.failure = state.get("error") or ""
                if self.failure_service is None:
                    self.failure_service, self.failure_at = ServiceTracker(), 0.0
            self._tick_failed()
        elif status in ("running", "connecting", "reconnecting"):
            with self.lock:
                self.failure = self.failure_service = None

    def _tick_failed(self) -> None:
        """One no-signal second per second while the input is failed."""
        with self.lock:
            now = time.time()
            if self.failure_service is not None and now - self.failure_at >= 1.0:
                self.failure_at = now
                self.failure_service.update(now, second_flags(packets=0))

    def _event(self, kind, args, kwargs, acknowledge=True):
        if kind == "state":
            with self.lock:
                state = args[0]
                taken = state.get("snapshot_at")
                if taken is not None and taken < self.control_at:
                    state = {**state, "recording": self.snapshot.get("recording"),
                             "trigger": self.snapshot.get("trigger")}
                self.snapshot = state
            self._note_failure(state)
            self._describe_trigger_recording(args[0].get("recording"))
        elif kind == "analyze":
            analysis_id = self.on_recording_done(Path(args[0]))
            if acknowledge and not self.stop_event.is_set():
                self._call("analysis_done", args[0], analysis_id)
        elif kind in {"group_fired", "group_ended", "group_heartbeat"}:
            if kind == "group_ended":
                self._write_group_origin(args[0])
            if self.on_group_event:
                self.on_group_event(kind, args[0])
        elif kind in {"metric", "alarm", "scte35", "pid_metrics", "tr101290_minute"}:
            getattr(self.store, kind)(*args, **kwargs)
            self.telemetry_error = ""

    def write_origin(self, path: str, origin: dict[str, Any]) -> None:
        """Store capture_meta.origin of a group member file (the cluster's probe replaces this to call media-catalog)."""
        self.store.update_media_meta(str(Path(path).resolve()), {"origin": origin})

    def _write_group_origin(self, info: dict[str, Any]) -> None:
        try:
            origin = capturegroup.build_origin(info["group"], info["name"], info["stream_id"], info.get("measured"))
            self.write_origin(info["path"], origin)
        except Exception as exc:
            self.telemetry_error = str(exc)

    def _describe_trigger_recording(self, recording) -> None:
        meta = self.trigger_meta
        if (
            not meta
            or not recording
            or recording.get("kind") != "trigger"
            or recording["path"] == self.described_path
        ):
            return
        self.described_path = recording["path"]
        try:
            self.store.set_capture_meta(
                str(Path(recording["path"]).resolve()),
                meta["title"],
                meta["reference"],
                meta["description"],
                f"Triggered capture ({recording.get('trigger_reason') or 'event'}) of input {meta['input']}",
            )
            group = capturegroup.group_of(recording)
            if group:
                self.write_origin(recording["path"], capturegroup.build_origin(
                    group, recording["name"], self.config.id,
                    {"t0": group.get("t0"), "cmd_latency_ms": recording.get("cmd_latency_ms"),
                     "trigger_reason": recording.get("trigger_reason")},
                ))
        except Exception as exc:
            self.telemetry_error = str(exc)

    @staticmethod
    def _terminate_group(process) -> None:
        if os.name == "posix":
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
        if process.is_alive():
            process.join(timeout=1)
        if os.name == "posix":
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        if process.is_alive():
            process.kill()

    def pid_names(self):
        return self.state().get("pid_names", {})

    def capture(self, **kwargs):
        return self._call("capture", **kwargs)

    def _controlled(self, **fields) -> None:
        with self.lock:
            self.snapshot = {**self.snapshot, **fields}
            self.control_at = time.time()

    def start_recording(self, *args, **kwargs):
        result = self._call("start_recording", *args, **kwargs)
        self._controlled(recording=result)
        return result

    def stop_recording(self, **kwargs):
        result = self._call("stop_recording", **kwargs)
        self._controlled(recording=None)
        return result

    def group_fire(self, *args, **kwargs):
        result = self._call("group_fire", *args, **kwargs)
        if result:
            self._controlled(recording=result)
        return result

    def arm_trigger(self, spec):
        result = self._call("arm_trigger", spec)
        self._controlled(trigger=result)
        return result

    def disarm_trigger(self):
        result = self._call("disarm_trigger")
        self._controlled(trigger=result)  # None: the card shows the input disarmed on the very next status request
        return result

    def bitrate_history(self, seconds):
        return self._call("bitrate_history", seconds)

    def pid_stats(self, seconds):
        return self._call("pid_stats", seconds)

    def srt_report(self):
        return self._call("srt_report")

    def request_thumbnail(self):
        profile, image = self._call("thumbnail")
        self._thumbnail = image
        return profile

    def thumbnail(self):
        return getattr(self, "_thumbnail", None)

    def clear_history(self):
        return self._call("clear_history")

    def capture_in_use(self, path):
        return self._call("capture_in_use", path)
