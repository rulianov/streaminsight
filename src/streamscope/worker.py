"""Heavy jobs run in a low-priority child process so they cannot starve the live receivers.

The live input threads share one Python interpreter lock with everything else in the service.
Parsing a capture in-process holds that lock and the receive loop falls behind, so the kernel
drops datagrams. A child process has its own interpreter lock and a lower CPU priority.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
from collections import deque
from pathlib import Path
from typing import Any, Callable

NICE_LEVEL = 15


def run_job(task: str, params: dict[str, Any], progress: Callable[[float], None] | None = None,
            timeout: float | None = None, isolate: bool = False) -> Any:
    handle, name = tempfile.mkstemp(prefix="streamscope-job-", suffix=".json")
    os.close(handle)
    command = [sys.executable, "-m", "streamscope.worker", task, json.dumps(params), name]
    process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, start_new_session=isolate)
    def terminate():
        if process.poll() is None:
            if isolate and os.name == "posix":
                try: os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError: pass
            else: process.kill()
    timer = threading.Timer(timeout, terminate) if timeout else None
    if timer:
        timer.start()
    tail: deque[str] = deque(maxlen=12)
    try:
        assert process.stderr is not None
        for line in process.stderr:
            if line.startswith("PROGRESS "):
                if progress:
                    try:
                        progress(float(line.split()[1]))
                    except ValueError:
                        pass
            elif line.strip():
                tail.append(line.rstrip())
        code = process.wait()
        if code:
            message = next((line[7:] for line in reversed(tail) if line.startswith("ERROR: ")), None)
            raise ValueError(message or (tail[-1] if tail else f"{task} job failed (exit {code})"))
        return json.loads(Path(name).read_text())
    finally:
        if timer:
            timer.cancel()
        Path(name).unlink(missing_ok=True)


def _analyze(params: dict[str, Any], progress: Callable[[float], None]) -> Any:
    from .analyzer import analyze_file
    return analyze_file(params["path"], progress)


def _frame_index(params: dict[str, Any], progress: Callable[[float], None]) -> Any:
    from .media import build_frame_index
    return build_frame_index(Path(params["path"]), int(params["stream"]), Path(params["cache_dir"]))


def _audio_levels(params: dict[str, Any], progress: Callable[[float], None]) -> Any:
    from .audio import analyze_audio
    return analyze_audio(Path(params["path"]), progress)


def _selftest(params: dict[str, Any], progress: Callable[[float], None]) -> Any:
    return {"pid": os.getpid(), "nice": os.nice(0)}


def _align(params: dict[str, Any], progress: Callable[[float], None]) -> Any:
    from .alignment import align
    return align(params, progress)


def _captions(params: dict[str, Any], progress: Callable[[float], None]) -> Any:
    from .captions import analyze
    return analyze(params, progress)


def _pq(params: dict[str, Any], progress: Callable[[float], None]) -> Any:
    from .pq import run
    return run(params, progress)


TASKS = {"analyze": _analyze, "frame_index": _frame_index, "audio_levels": _audio_levels,
         "align": _align, "captions": _captions, "pq": _pq, "selftest": _selftest}


def main() -> None:
    task, params, out = sys.argv[1:4]
    try:
        os.nice(NICE_LEVEL)
    except OSError:
        pass

    state: dict[str, Any] = {"value": 0.0, "stage": None}

    def emit() -> None:
        # "PROGRESS p [stage done total]": an old parser reads only the second token (cycle 28)
        line = f"PROGRESS {state['value']:.4f}"
        if state["stage"]:
            line += " {} {} {}".format(*state["stage"])
        print(line, file=sys.stderr, flush=True)

    def progress(value: float) -> None:
        state["value"] = min(max(value, 0.0), 1.0)
        emit()

    def detail(stage: str, done: int, total: int) -> None:
        state["stage"] = (stage, int(done), int(total))
        emit()

    progress.detail = detail  # type: ignore[attr-defined]

    try:
        from . import cachectl
        data = json.loads(params)
        # cycle 24: a job holds leases on the cache entries it reads (heartbeat), PQ comparisons pin them at the end
        spec = data.pop("cache_job", None) if isinstance(data, dict) else None
        with cachectl.job_scope(spec):
            result = TASKS[task](data, progress)
        Path(out).write_text(json.dumps(result, default=str))
    except (ValueError, OSError, KeyError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr, flush=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
