"""May this process send signals? Probed once, at import.

The containerd default AppArmor profile on the k3s node refuses kill(2) with EPERM (archive/cycles-0-25:docs/cycle13-deploy-notes.md), so an
in-image test pod without `appArmorProfile: Unconfined` cannot signal its children (nor, depending on the profile, itself).
Tests that need it are skipped with the probe's reason instead of failing on PermissionError. Where signals work (a
developer machine, an Unconfined pod) they run as before. The same file is copied into every service that needs it.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
import unittest
from functools import cache


@cache
def child_signal_denied() -> str:
    """'' when SIGKILL to a child's process group works, else why not."""
    try:
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(3)"], start_new_session=True,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as exc:
        return f"cannot start a child process: {exc}"
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except PermissionError as exc:
        return f"signalling a child process is not permitted here (AppArmor profile?): {exc}"
    finally:
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            pass
    return ""


@cache
def self_signal_denied() -> str:
    """'' when kill(getpid(), sig) works, else why not (only probed from the main thread, as signal handlers need it)."""
    if threading.current_thread() is not threading.main_thread():
        return ""
    seen: list[int] = []
    old = signal.signal(signal.SIGUSR2, lambda signum, _frame: seen.append(signum))
    try:
        os.kill(os.getpid(), signal.SIGUSR2)
        end = time.monotonic() + 1.0
        while not seen and time.monotonic() < end:
            time.sleep(0.01)
    except PermissionError as exc:
        return f"signalling this process is not permitted here (AppArmor profile?): {exc}"
    finally:
        signal.signal(signal.SIGUSR2, old)
    return "" if seen else "a signal sent to this process was not delivered"


def needs_child_signals(obj):
    reason = child_signal_denied()
    return unittest.skip(reason)(obj) if reason else obj


def needs_self_signals(obj):
    reason = self_signal_denied()
    return unittest.skip(reason)(obj) if reason else obj
