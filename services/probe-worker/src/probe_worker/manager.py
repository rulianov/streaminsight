"""ProbeManager: a duck-typed single-source `MonitorManager` (design 0, 4).

The command methods are the UNMODIFIED `MonitorManager` functions, bound here as methods of a class that has only the attributes they touch
(`workers`, `settings`, `store`, `capture`, `_input_label`, `_worker`). Error texts, capture metadata texts (`source`), trigger metadata
(`trigger_meta`) and result shapes are therefore the monolith's byte for byte; the same pattern passed parity in cycles 5, 6 and 11.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from streamscope.monitor import MonitorManager

from .clients import AnalysisClient
from .log import log


class ProbeManager:
    MEDIA_EXTENSIONS = MonitorManager.MEDIA_EXTENSIONS
    capture = MonitorManager.capture
    capture_buffer = MonitorManager.capture_buffer
    start_recording = MonitorManager.start_recording
    stop_recording = MonitorManager.stop_recording
    arm_trigger = MonitorManager.arm_trigger
    disarm_trigger = MonitorManager.disarm_trigger
    thumbnail = MonitorManager.thumbnail
    pid_stats = MonitorManager.pid_stats
    _input_label = MonitorManager._input_label
    _worker = MonitorManager._worker
    _worker_for = MonitorManager._worker_for
    _write_origin = MonitorManager._write_origin
    # cycle 30 (monolith 0.21.0): the transport independent member functions, bound unmodified
    group_member_start = MonitorManager.group_member_start
    group_member_stop = MonitorManager.group_member_stop
    group_member_buffer = MonitorManager.group_member_buffer
    group_member_arm = MonitorManager.group_member_arm
    group_member_disarm = MonitorManager.group_member_disarm
    group_member_fire = MonitorManager.group_member_fire

    def __init__(self, public_config: dict[str, Any], worker: Any, store: Any, analysis: AnalysisClient | None = None,
                 capture_dir: str | Path | None = None) -> None:
        self.capture_dir = Path(capture_dir) if capture_dir is not None else Path(getattr(worker, "capture_dir", "."))
        self.workers = {public_config["id"]: worker}
        self.settings = {"streams": [public_config]}
        self.store = store                                  # SafeMeta: a metadata failure never fails a capture
        self.analysis = analysis
        self.analysis_failures = 0

    def delete_capture(self, path: str | Path) -> dict[str, Any]:
        """Used only by `group_member_stop(delete=True)`, the rollback of a failed group start (a few hundred ms of fresh recording of a
        group that never started). Same guards as the monolith's `delete_capture` (directly inside the capture directory, media
        extension, not a symlink); the catalog row is removed best effort. User deletes go through media-catalog, never here."""
        requested = Path(path)
        file_path = requested.resolve()
        if requested.is_symlink() or file_path.parent != self.capture_dir.resolve():
            raise ValueError("only files directly inside the capture directory can be deleted")
        if file_path.suffix.lower() not in self.MEDIA_EXTENSIONS or not file_path.is_file():
            raise ValueError("capture file does not exist or is not a transport stream")
        size = file_path.stat().st_size
        file_path.unlink()
        cleanup = getattr(self.store, "delete_file_meta", None)
        if cleanup:
            cleanup(str(file_path))
        return {"deleted": True, "path": str(file_path), "bytes": size}

    def analyze_async(self, path: str | Path) -> int:
        """`analyze_async` of the monolith started a subprocess job and returned the analysis id; the id now comes from ts-analysis
        (`POST /v1/analyses`, 3 s). Raises OSError when the service cannot be reached."""
        if self.analysis is None:
            raise OSError("analysis is not configured")
        return self.analysis.analyze(str(Path(path)))

    def on_recording_done(self, path: Path) -> int | None:
        """ProcessWorker's callback (supervisor thread, called from the 'analyze' event): the id, or None when ts-analysis is down.
        None still reaches the receiver (`analysis_done`), so the recording state is consistent and the heartbeat is not disturbed."""
        try:
            return self.analyze_async(path)
        except OSError as exc:
            self.analysis_failures += 1
            log("analysis.failed", level="warning", error=type(exc).__name__)
            return None
