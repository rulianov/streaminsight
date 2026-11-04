"""A scripted stand-in for ProcessWorker (what the unbound MonitorManager methods and the command handler call)."""
from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any


class StubWorker:
    def __init__(self, source_id: str, capture_dir: Path) -> None:
        self.source_id, self.capture_dir = source_id, Path(capture_dir)
        self.lock = threading.RLock()
        self.snapshot: dict[str, Any] = {"id": source_id, "status": "running", "recording": None, "trigger": None, "metrics": {},
                                         "snapshot_at": time.time()}
        self.trigger_meta: dict[str, str] | None = None
        self.calls: list[tuple[str, tuple]] = []
        self.thumb: tuple[dict[str, Any], bytes | None] = ({"eligible": True, "program": 1, "pid": 256, "age_s": 2.5}, b"\xff\xd8JPEG\xff\xd9")
        self.error: Exception | None = None            # raised by every command when set
        self.in_use_paths: set[str] = set()
        self.restarts = 0
        self.stopped = False

    def _call(self, name: str, *args: Any) -> None:
        self.calls.append((name, args))
        if self.error is not None:
            raise self.error

    def is_alive(self) -> bool:
        return True

    def state(self) -> dict[str, Any]:
        return {**self.snapshot, "receiver_restarts": self.restarts, "snapshot_age_s": 0.0}

    def capture(self) -> Path:
        self._call("capture")
        self.capture_dir.mkdir(parents=True, exist_ok=True)
        path = self.capture_dir / f"{self.source_id}-20260102-030405-buffer.ts"
        path.write_bytes(b"\x47" * 188)
        return path

    def start_recording(self, duration_s: Any, include_buffer: bool, analyze: bool) -> dict[str, Any]:
        self._call("start_recording", duration_s, include_buffer, analyze)
        path = self.capture_dir / f"{self.source_id}-20260102-030405-rec-{int(duration_s) if duration_s else 'manual'}.ts"
        state = {"path": str(path), "name": path.name, "started": 1.0, "elapsed_s": 0.0, "duration_s": duration_s, "bytes": 0}
        self.in_use_paths.add(str(path))
        return state

    def stop_recording(self) -> dict[str, Any]:
        self._call("stop_recording")
        return {"path": "/x/rec.ts", "bytes": 188, "reason": "stopped manually", "analysis_id": None}

    def arm_trigger(self, spec: dict[str, Any]) -> dict[str, Any]:
        self._call("arm_trigger", spec)
        return {"armed": True, **spec}

    def disarm_trigger(self) -> dict[str, Any] | None:
        self._call("disarm_trigger")
        return {"armed": False}

    def request_thumbnail(self) -> dict[str, Any]:
        self._call("request_thumbnail")
        return self.thumb[0]

    def thumbnail(self) -> bytes | None:
        return self.thumb[1]

    def pid_stats(self, seconds: int) -> dict[str, Any]:
        self._call("pid_stats", seconds)
        return {"seconds": seconds, "samples": 3, "pids": {"256": {"avg": 1.0}}}

    def bitrate_history(self, seconds: int) -> dict[str, Any]:
        self._call("bitrate_history", seconds)
        return {"samples": [{"t": 1.0, "ts": 2}], "seconds": seconds}

    def srt_report(self) -> dict[str, Any]:
        self._call("srt_report")
        return {"connected": True, "rtt_ms": 0.2}

    def clear_history(self) -> None:
        self._call("clear_history")

    def capture_in_use(self, path: str) -> bool:
        self._call("capture_in_use", path)
        return path in self.in_use_paths

    def stop(self) -> None:
        self.stopped = True

    def join(self, timeout: float | None = None) -> None:
        pass
