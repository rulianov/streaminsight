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

    def __init__(self, public_config: dict[str, Any], worker: Any, store: Any, analysis: AnalysisClient | None = None) -> None:
        self.workers = {public_config["id"]: worker}
        self.settings = {"streams": [public_config]}
        self.store = store                                  # SafeMeta: a metadata failure never fails a capture
        self.analysis = analysis
        self.analysis_failures = 0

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
