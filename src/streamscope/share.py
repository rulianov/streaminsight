"""Read-only sharing (2.5.0, package 5A): the routes that manage shares from Admin. Empty until 5A fills it."""
from __future__ import annotations

from typing import Any


def handle(handler: Any, method: str, path: str, query: dict[str, str]) -> bool:
    """The route module of the single application (api_ext.MODULES)."""
    return False
