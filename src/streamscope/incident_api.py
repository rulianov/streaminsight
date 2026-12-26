"""/api/incidents (2.7.0, package 7A): empty until then. See docs/design/incidents-contract.md and incidents.py."""
from __future__ import annotations

from typing import Any


def handle(handler: Any, method: str, path: str, query: dict[str, str]) -> bool:
    """The route module of the single application (api_ext.MODULES)."""
    return False
