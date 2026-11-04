"""Shadow comparison (design 4.4): for every forwarded request the registry also runs the UNMODIFIED legacy method on its own state
(RegistryManager built from the cache, a null writer) and compares its result with legacy-core's answer. A mismatch increments
`registry_shadow_mismatch_total{endpoint}` and logs the endpoint, id and differing FIELD NAMES, never values. Gate G3: 0.

The shadow also supplies the "type pre-check" (4.5): when it passes (legacy would accept) but the resulting config cannot be stored
in the CRD, the API answers 400 with the documented text instead of forwarding.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .crmap import PUBLIC_KEYS, full_item, storable_problem, values_equal
from .log import log
from .manager import RegistryManager
from .metrics import Metrics

CAUGHT = (KeyError, TypeError, ValueError, OSError)


@dataclass
class Outcome:
    ok: bool
    value: Any = None
    error: str = ""
    crashed: bool = False                      # an exception legacy does not map to 400 (e.g. AttributeError): no comparison
    entry: dict[str, Any] | None = None        # the stored dict after a successful save (with the Saved placeholder)


def _run(cache: Any, fn: Any) -> Outcome:
    manager = RegistryManager.from_cache(cache)
    try:
        value = fn(manager)
    except CAUGHT as exc:
        return Outcome(False, error=str(exc))
    except Exception as exc:                   # noqa: BLE001  (shadow must never break the real request)
        return Outcome(False, error=type(exc).__name__, crashed=True)
    return Outcome(True, value=value, entry=None)


def save(cache: Any, data: dict[str, Any]) -> Outcome:
    def go(manager: RegistryManager) -> Any:
        result = manager.save_stream(data)
        manager_entry = next((i for i in manager.settings["streams"] if i["id"] == data.get("id")), None)
        go.entry = manager_entry                              # type: ignore[attr-defined]
        return result
    outcome = _run(cache, go)
    if outcome.ok:
        outcome.entry = getattr(go, "entry", None)
    return outcome


def enabled(cache: Any, source_id: str, flag: bool) -> Outcome:
    def go(manager: RegistryManager) -> Any:
        result = manager.set_enabled(source_id, flag)
        go.entry = next((i for i in manager.settings["streams"] if i["id"] == source_id), None)   # type: ignore[attr-defined]
        return result
    outcome = _run(cache, go)
    if outcome.ok:
        outcome.entry = getattr(go, "entry", None)
    return outcome


def delete(cache: Any, source_id: str) -> Outcome:
    return _run(cache, lambda manager: manager.delete_stream(source_id))


def preview(cache: Any, rows: list[dict[str, Any]]) -> Outcome:
    return _run(cache, lambda manager: manager.import_streams(rows))


def precheck(outcome: Outcome) -> str | None:
    """The 400 text of a documented deviation (D1-D3b) when legacy would accept but the CRD cannot hold the result."""
    if outcome.ok and outcome.entry is not None:
        return storable_problem(full_item(outcome.entry))
    return None


def precheck_changes(outcome: Outcome) -> str | None:
    if not outcome.ok:
        return None
    for change in outcome.value.get("changes", []):
        if change["action"] in ("add", "update"):
            problem = storable_problem(full_item({k: v for k, v in change["config"].items() if k != "passphrase_set"}))
            if problem:
                return problem
    return None


# ------------------------------------------------------------------ comparison
def _config_diff(shadow: dict[str, Any], legacy: dict[str, Any]) -> list[str]:
    names = [k for k in PUBLIC_KEYS if k in legacy and not values_equal(shadow.get(k), legacy.get(k))]
    if "passphrase_set" in legacy and bool(shadow.get("passphrase_set")) != bool(legacy.get("passphrase_set")):
        names.append("passphrase_set")
    if shadow.get("status") == "disabled" and legacy.get("status") != "disabled":
        names.append("status")
    if legacy.get("status") == "disabled" and shadow.get("status") != "disabled":
        names.append("status")
    return names


def compare_save(outcome: Outcome, status: int, body: Any) -> list[str]:
    if outcome.crashed:
        return []
    if status == 201 or status == 200:
        if not outcome.ok:
            return ["status"]
        return _config_diff(outcome.value, body if isinstance(body, dict) else {})
    if status == 400:
        if outcome.ok:
            return ["status"]
        return [] if isinstance(body, dict) and body.get("error") == outcome.error else ["error"]
    return []


def compare_delete(outcome: Outcome, status: int, body: Any) -> list[str]:
    if outcome.crashed or status != 200 or not isinstance(body, dict):
        return []
    return [] if outcome.ok and outcome.value == body.get("deleted") else ["deleted"]


def compare_import(outcome: Outcome, status: int, body: Any, applying: bool = False) -> list[str]:
    if outcome.crashed or not isinstance(body, dict):
        return []
    if status == 400 and "changes" not in body:
        return []                                             # revision / confirmation errors only legacy can know
    if status not in (200, 400):
        return []
    if not outcome.ok:
        return ["status"]
    shadow = outcome.value
    names = []
    if len(shadow["changes"]) != len(body.get("changes", [])):
        names.append("changes")
    else:
        for mine, theirs in zip(shadow["changes"], body["changes"]):
            if mine["row"] != theirs["row"] or mine["action"] != theirs["action"]:
                names.append("changes")
                break
            diff = _config_diff(mine["config"], theirs["config"])
            if diff:
                names.extend(f"changes.{d}" for d in diff)
                break
    if shadow["errors"] != body.get("errors"):
        names.append("errors")
    if applying and bool(body.get("applied")) != (not shadow["errors"]):
        names.append("applied")
    return names


def record(metrics: Metrics, endpoint: str, source_id: str | None, names: list[str]) -> None:
    if names:
        metrics.inc("registry_shadow_mismatch_total", endpoint=endpoint)
        log("shadow.mismatch", level="warning", endpoint=endpoint, id=source_id, fields=sorted(set(names)))
