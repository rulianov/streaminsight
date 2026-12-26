"""Ad marker supervision (2.7.0, package 7B): empty until then. See docs/design/incidents-contract.md.

The settings of a channel are `channel_settings.markers_of`.
"""
from __future__ import annotations

from typing import Any


def start(manager: Any) -> None:
    """Start the supervision in the single application; app.py calls this once (package 7A adds the call)."""


def handle(handler: Any, method: str, path: str, query: dict[str, str]) -> bool:
    """The route module of the single application (api_ext.MODULES)."""
    return False
