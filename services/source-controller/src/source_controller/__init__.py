"""source-controller: the LiveSource operator (docs/design/cycle13-source-controller.md)."""
from __future__ import annotations


def _version() -> str:
    try:
        from importlib.metadata import version
        return version("source-controller")
    except Exception:                                         # noqa: BLE001  (running from a checkout)
        return "0"


__version__ = _version()
