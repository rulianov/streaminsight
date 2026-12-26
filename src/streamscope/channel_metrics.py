"""Prometheus channel status, GET /metrics/channels (2.6.0, package 6B). Route module of api_ext.py."""
from __future__ import annotations

from typing import Any


def handle(handler: Any, method: str, path: str, query: dict[str, str]) -> bool:
    return False
