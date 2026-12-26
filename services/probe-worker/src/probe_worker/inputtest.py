"""`python -m probe_worker test` (2.3.0): the one-off pod source-controller starts to test an input before it is saved.

The pod has the spec file and passphrase of a probe, so interface and node selection match a real input, but it publishes
nothing: no NATS, no catalog, no captures. It listens, writes the result (streamscope.input_test) to the termination message,
which holds at most 4 KB, and ends. Kubernetes stops the pod after 45 s; the alarm below is the same limit inside it.
"""
from __future__ import annotations

import json
import os
import signal
from pathlib import Path
from typing import Any, Mapping

from .config import ConfigError, Settings, load
from .log import log

TERMINATION_LOG = "/dev/termination-log"
MAX_MESSAGE = 4000
SELF_LIMIT_S = 40


def compact(answer: dict[str, Any]) -> str:
    """The result as JSON of at most MAX_MESSAGE bytes: tracks are left out from the end until it fits."""
    while True:
        text = json.dumps(answer, separators=(",", ":"))
        if len(text.encode()) <= MAX_MESSAGE or not (answer.get("audio") or answer.get("video")):
            return text
        longest = "audio" if len(answer.get("audio") or []) >= len(answer.get("video") or []) else "video"
        answer = {**answer, longest: answer[longest][:-1]}


def run(env: Mapping[str, str] | None = None) -> int:
    env = os.environ if env is None else env
    from streamscope import input_test, monitor

    try:
        cfg = load(Settings.from_env(env))
        monitor.SRT_TOOL = cfg.settings.srt_receiver
        answer = input_test.listen(monitor.StreamConfig(**cfg.legacy))
    except ConfigError as exc:
        log("inputtest.invalid", level="error", fields=list(exc.fields))
        answer = input_test.result("failed", "The input could not be opened. Check the address, port and interface.")
    except Exception as exc:                            # noqa: BLE001 - the text could hold a value of the input
        log("inputtest.crash", level="error", error=type(exc).__name__)
        answer = input_test.result("failed", input_test.NOT_RUN)
    Path(env.get("PROBE_TERMINATION_LOG") or TERMINATION_LOG).write_text(compact(answer))
    log("inputtest.done", state=answer["state"], receiving=answer["receiving"])
    return 0


def main() -> int:
    signal.signal(signal.SIGALRM, lambda *_: os._exit(1))
    signal.alarm(SELF_LIMIT_S)
    return run()
