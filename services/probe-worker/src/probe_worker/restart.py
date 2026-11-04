"""RECEIVER_RESTART for the cases the in-pod legacy supervisor cannot see (design 0, 9.4).

1. Receiver child crash or hang: raised by the unmodified `ProcessWorker` itself (not here).
2. Container restart (supervisor crash, OOM kill, watchdog exit): the Memory `emptyDir` `/run/si-probe` outlives containers, not the pod.
   A boot marker there means "this is not the first start of this pod".
3. Pod replaced (fixture now, operator later): the previous pod's KV entry exists, is younger than 60 s, is from another pod (`pod_uid`) and is
   not `stopped`.
A graceful stop writes `stopped`, so it raises nothing, as a legacy config restart raises nothing.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

RESTART_TEXT = "Receiver exited ({what}); {reason}; restarting. Live counters and buffers reset."
UNEXPECTED = "unexpected exit"
KV_MAX_AGE_S = 60.0


def restart_message(what: str, reason: str = UNEXPECTED) -> str:
    return RESTART_TEXT.format(what=what, reason=reason or UNEXPECTED)


def container_restart(run_dir: str | Path) -> str | None:
    """Call once at start. Returns the alarm message when a boot marker exists (this container is a restart), else None."""
    directory = Path(run_dir)
    directory.mkdir(parents=True, exist_ok=True)
    marker, last = directory / "boot", directory / "last-exit"
    message = None
    try:
        starts = int(marker.read_text().strip() or "1")
    except FileNotFoundError:
        starts = 0
    except (OSError, ValueError):
        starts = 1                                            # unreadable marker: it existed, so this is a restart
    if starts:
        try:
            reason = last.read_text().strip()
        except OSError:
            reason = ""
        message = restart_message(f"container restart {starts}", reason or UNEXPECTED)
    try:
        marker.write_text(str(starts + 1))
        last.unlink(missing_ok=True)
    except OSError:
        pass
    return message


def record_exit(run_dir: str | Path, reason: str) -> None:
    """Remember why this container is going away (watchdog stall, signal) for the next start's alarm text."""
    try:
        (Path(run_dir) / "last-exit").write_text(reason[:200])
    except OSError:
        pass


def pod_replaced(previous: dict[str, Any] | None, now: float, pod_uid: str, boot: str) -> str | None:
    """Alarm message when `previous` (the KV value of the same CR) shows another pod that was alive a moment ago."""
    if not isinstance(previous, dict):
        return None
    if previous.get("status") == "stopped":
        return None
    published = previous.get("published_at")
    if not isinstance(published, (int, float)) or not 0 <= now - published < KV_MAX_AGE_S:
        return None
    if pod_uid and previous.get("pod_uid"):
        if previous["pod_uid"] == pod_uid:
            return None                                       # same pod: case 2 owns it
    elif previous.get("boot") == boot:
        return None
    return restart_message("pod replaced")
