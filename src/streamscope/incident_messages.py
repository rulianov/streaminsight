"""Which destinations get incident messages, /api/incident-messages (2.7.0, package 7C): empty until then.

See docs/design/incidents-contract.md; what a message says is `incidents.message`.
"""
from __future__ import annotations

from typing import Any


def handle(handler: Any, method: str, path: str, query: dict[str, str]) -> bool:
    """The route module of the single application (api_ext.MODULES)."""
    return False
