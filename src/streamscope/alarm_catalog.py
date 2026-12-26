"""The alarm explanation catalogue (2.2.0, docs/design/product-implementation-plan.md 3.3).

One file, ``static/ui/alarm-catalog.json``: the page loads it over HTTP, Python reads the same packaged file here. It has
an entry for every code of ``notify.ALARMS``; ``notify`` keeps the priorities and codes.
"""
from __future__ import annotations

import json
from functools import lru_cache
from importlib.resources import files
from typing import Any

CLASSES = ("viewer", "technical", "monitor")


@lru_cache(maxsize=1)
def load() -> dict[str, Any]:
    """The whole catalogue. Cached and shared: do not change it."""
    return json.loads(files("streamscope").joinpath("static", "ui", "alarm-catalog.json").read_text(encoding="utf-8"))


def entry(code: str, variant: str | None = None, catalog: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """The texts of one code, with those of ``variant`` ("video" or "audio") laid over them; None for an unknown code."""
    found = (catalog or load())["alarms"].get(code)
    if found is None:
        return None
    merged = {key: value for key, value in found.items() if key != "variants"}
    merged.update(found.get("variants", {}).get(variant or "", {}))
    return merged


def alarm_class(code: str, catalog: dict[str, Any] | None = None) -> str:
    """viewer, technical or monitor. An unknown code counts as viewer, so it is never hidden."""
    found = entry(code, catalog=catalog)
    return found["class"] if found else "viewer"


def name(code: str, variant: str | None = None, catalog: dict[str, Any] | None = None) -> str:
    """The readable name; the code itself for an unknown code."""
    found = entry(code, variant, catalog)
    return found["name"] if found else code


def role_name(role: str, catalog: dict[str, Any] | None = None) -> str:
    """Whom to tell, for the ``tell`` key of an entry."""
    return (catalog or load())["roles"].get(role, role)
