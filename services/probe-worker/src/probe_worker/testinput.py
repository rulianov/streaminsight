"""Gated `file://` loopback test input (cycle 14, design docs/design/cycle14-scale-benchmark.md 4.3).

A LiveSource whose url is `file:///opt/si-loadgen/ts/20.ts?realtime=1&mbps=20` is accepted ONLY when `PROBE_TEST_INPUTS=1` (the bench settings ConfigMap sets it;
the production ConfigMap never does) AND the pacer binary exists (`PROBE_TEST_PACER`, present only in the `-bench` image). The supervisor then starts the pacer
as a supervised child that sends the stream at its real rate to `127.0.0.1:<free port>`, and the UNMODIFIED receiver child is handed `udp://127.0.0.1:<port>`:
same socket path, SO_RCVBUF, kernel timestamps and drop counters as a real unicast input; only the NIC is missing.

Nothing here runs unless the url scheme is `file`; production images and CRs cannot reach it.
"""
from __future__ import annotations

import os
import socket
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit

from .log import log

DEFAULT_PACER = "/opt/si-loadgen/bin/si-pace"
ALLOWED_ROOTS = ("/opt/si-loadgen/ts/",)           # assets baked into the bench image; no arbitrary file reads
MAX_MBPS = 200.0


class TestInputError(Exception):
    """The file:// url cannot be served; `fields` names the field (never a value)."""

    def __init__(self, message: str, fields: tuple[str, ...] = ("url",)) -> None:
        super().__init__(message)
        self.fields = fields


def is_file_url(url: str) -> bool:
    return urlsplit(str(url)).scheme.lower() == "file"


@dataclass(frozen=True)
class TestInput:
    path: str
    mbps: float
    port: int
    pacer: str

    @property
    def receiver_url(self) -> str:
        return f"udp://127.0.0.1:{self.port}"

    def command(self) -> list[str]:
        return [self.pacer, "--file", self.path, "--mbps", f"{self.mbps:g}", "--dest", f"127.0.0.1:{self.port}"]


def free_udp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def parse(url: str, enabled: bool, pacer: str, port: int | None = None, exists: Callable[[str], bool] = os.path.exists) -> TestInput:
    """Validate a file:// url. Raises TestInputError (field names only) unless every condition holds."""
    if not enabled:
        raise TestInputError("file:// inputs need PROBE_TEST_INPUTS=1 (test image only)")
    parts = urlsplit(url)
    if parts.netloc:
        raise TestInputError("file:// url must not have a host")
    path = os.path.normpath(parts.path)
    if not any(path.startswith(root) for root in ALLOWED_ROOTS):
        raise TestInputError("file:// path is outside the test asset directory")
    query = parse_qs(parts.query)
    if query.get("realtime", [""])[0] != "1":
        raise TestInputError("file:// input needs realtime=1")
    try:
        mbps = float(query.get("mbps", [""])[0])
    except ValueError:
        raise TestInputError("file:// input needs a numeric mbps") from None
    if not 0 < mbps <= MAX_MBPS:
        raise TestInputError("file:// mbps is out of range")
    if not exists(pacer):
        raise TestInputError("pacer binary is not present (not the -bench image)", ("PROBE_TEST_PACER",))
    if not exists(path):
        raise TestInputError("test asset file is not present")
    return TestInput(path=path, mbps=mbps, port=port if port is not None else free_udp_port(), pacer=pacer)


class PacerSupervisor:
    """Runs the pacer, restarts it with a short back-off when it exits (a restart shows as a short gap the receiver reports), stops it with the pod."""

    def __init__(self, test_input: TestInput, popen: Callable[..., Any] = subprocess.Popen, backoff_s: float = 1.0) -> None:
        self.input, self.popen, self.backoff_s = test_input, popen, backoff_s
        self.proc: Any = None
        self.restarts = 0
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, name="test-pacer", daemon=True)

    @property
    def pid(self) -> int | None:
        return getattr(self.proc, "pid", None)

    def start(self) -> None:
        self.proc = self.popen(self.input.command(), stdin=subprocess.DEVNULL)
        log("testinput.started", pid=self.pid, mbps=self.input.mbps, port=self.input.port)
        self.thread.start()

    def _run(self) -> None:
        while not self.stop_event.is_set():
            code = self.proc.wait()
            if self.stop_event.is_set():
                return
            log("testinput.exited", level="error", code=code)
            if self.stop_event.wait(self.backoff_s):
                return
            self.restarts += 1
            self.proc = self.popen(self.input.command(), stdin=subprocess.DEVNULL)

    def stop(self) -> None:
        self.stop_event.set()
        proc = self.proc
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except Exception:                                   # noqa: BLE001
                proc.kill()

    def cpu_seconds(self, proc_root: str = "/proc") -> float | None:
        """utime + stime of the pacer (its pod cgroup also counts it, so the benchmark subtracts it from the pod's CPU)."""
        pid = self.pid
        if pid is None:
            return None
        try:
            text = Path(f"{proc_root}/{pid}/stat").read_text()
            rest = text[text.rindex(")") + 2:].split()
            return (int(rest[11]) + int(rest[12])) / float(os.sysconf("SC_CLK_TCK"))
        except (OSError, ValueError, IndexError, AttributeError):
            return None

    def state(self) -> dict[str, Any]:
        return {"pid": self.pid, "restarts": self.restarts, "mbps": self.input.mbps, "cpu_s": self.cpu_seconds()}
