"""Spawn target of the receiver child (design 1, 5): applies the two optional seams, then calls the UNMODIFIED `receiver._receiver_main`.

`ProcessWorker.run` spawns `target=_receiver_main` by global name (receiver.py:300), so the supervisor rebinds
`receiver._receiver_main = probe_worker.child.main` (`install()`) before it starts the worker. `multiprocessing` (spawn) pickles the
function by its qualified name, so the fresh child interpreter imports `probe_worker.child` and runs `main`, which has the same signature.
In the child, `receiver._receiver_main` is still the original (the rebinding happens in the supervisor interpreter only), and it looks up
`monitor.StreamWorker` at call time, which is where the seams plug in.

The seams are chosen by environment variables that the supervisor sets before starting the worker (the spawned child inherits them):
  PROBE_RING_BUFFER=disk       -> DiskRing instead of the in-memory deque (PROBE_RING_DIR)
  PROBE_BIND_GROUP_ADDRESS=1   -> multicast socket bound to (group, port)
"""
from __future__ import annotations

import os
from typing import Any

from streamscope import monitor, receiver

# captured at import: in a fresh child this is the baseline function; in the supervisor `install()` runs after this import
ORIGINAL_MAIN = receiver._receiver_main if getattr(receiver._receiver_main, "__module__", "") != __name__ else None


class DiskRingMixin:
    """`__init__` calls the baseline and then swaps `self.ring`; nothing else changes."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        from .diskring import DiskRing
        self.ring = DiskRing(os.environ.get("PROBE_RING_DIR") or "/var/lib/si-ring")


def worker_class(env: dict[str, str] | None = None, base: type | None = None) -> type:
    """The StreamWorker class for this pod: the baseline class itself unless a seam is enabled."""
    env = os.environ if env is None else env
    base = base or monitor.StreamWorker
    mixins: list[type] = []
    if (env.get("PROBE_BIND_GROUP_ADDRESS") or "").lower() in ("1", "true", "yes", "on"):
        from .udp_bind import BindGroupMixin
        mixins.append(BindGroupMixin)
    if (env.get("PROBE_RING_BUFFER") or "memory") == "disk":
        mixins.append(DiskRingMixin)
    if not mixins:
        return base
    return type("ProbeStreamWorker", (*mixins, base), {"__module__": __name__})


def main(config: dict[str, Any], settings: dict[str, Any], control: Any, telemetry: Any, thumbnail_slots: Any) -> None:
    cls = worker_class()
    if cls is not monitor.StreamWorker:
        monitor.StreamWorker = cls
    original = ORIGINAL_MAIN or receiver._receiver_main
    original(config, settings, control, telemetry, thumbnail_slots)


def install() -> None:
    """Supervisor side: make `ProcessWorker.run` spawn `main` instead of the baseline function."""
    if ORIGINAL_MAIN is None:
        raise RuntimeError("probe_worker.child must be imported before receiver._receiver_main is rebound")
    receiver._receiver_main = main
