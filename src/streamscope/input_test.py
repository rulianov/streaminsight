"""Test an input before it is saved: /api/inputs/test (2.3.0, package 3A). The routes go here: see api_ext for how this module is called."""
from __future__ import annotations

from typing import Any


def handle(handler: Any, method: str, path: str, query: dict[str, str]) -> bool:
    return False
