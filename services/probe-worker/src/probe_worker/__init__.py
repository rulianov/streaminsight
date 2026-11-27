"""probe-worker: one live source per pod (docs/design/cycle12-probe-worker.md)."""
from __future__ import annotations


def _version() -> str:
    try:
        from importlib.metadata import version
        return version("probe-worker")
    except Exception:                                         # noqa: BLE001  (running from a checkout)
        return "0"


__version__ = _version()
PRODUCER_PREFIX = "probe-worker"
