"""StreamConfig <-> LiveSource mapping (design 3.1, 3.2, 4.2, 4.5). Pure functions, no I/O.

The mapping is one-to-one and lossless: every legacy field has exactly one place. The passphrase is NOT part of the spec: it lives in
a Secret of the same name as the CR, and the spec only carries `link.passphraseSecretRef.name` when one is set.
"""
from __future__ import annotations

import base64
import hashlib
import math
import re
import secrets
from dataclasses import fields
from typing import Any, Callable

from streamscope.monitor import StreamConfig, public_config

GROUP = "streaminsight.io"
VERSION = "v1alpha1"
API_VERSION = f"{GROUP}/{VERSION}"
KIND = "LiveSource"
PLURAL = "livesources"

L_COMPONENT = "streaminsight.io/component"
L_SOURCE_KEY = "streaminsight.io/source-key"
L_MANAGED_BY = "app.kubernetes.io/managed-by"
A_ENGINE = "streaminsight.io/engine"
A_RECORD = "streaminsight.io/record"
A_RESTART_AT = "streaminsight.io/restart-at"       # cycle 16a: request a pod replacement (counters reset); handled by source-controller
A_PASSPHRASE_GEN = "streaminsight.io/passphrase-generation"
COMPONENT_PASSPHRASE = "source-passphrase"

FIELD_ORDER = tuple(f.name for f in fields(StreamConfig))
INT_FIELDS = ("expected_bitrate_bps", "capture_seconds", "srt_latency_ms", "encryption_bits", "rist_buffer_ms")
FLOAT_FIELDS = ("bitrate_tolerance_percent", "df_limit_ms", "pcr_jitter_limit_ms", "pcr_repetition_limit_ms")
# TR 101 290 settings (monolith cycle 23). Written to the spec only when they differ from these defaults, so a CRD that does not
# list them yet (structural pruning) still round-trips every default input losslessly.
TR_DEFAULTS = {"pcr_repetition_limit_ms": 40.0, "psi_profile": "atsc"}
# Only mapped when the pinned streamscope baseline has them (BASELINE 1eab3b9 does not; a StreamConfig would reject the keys).
HAS_TR = "psi_profile" in FIELD_ORDER
BOOL_FIELDS = ("enabled", "pcr_accuracy_alarm")
MAX_ID = 253
MAX_TEXT = {"name": 4096, "url": 4096, "interface": 256}
INT64 = 1 << 63

# Public (secret-free) keys of a legacy dict
PUBLIC_KEYS = tuple(k for k in FIELD_ORDER if k != "passphrase")


# Stands for a SAVED passphrase during validation (design 2.1 PLACEHOLDER; never written anywhere, never shown). It must be an exact `str`
# (link_settings checks `type(...) is str`) that passes PASSPHRASE_RE and the SRT (10-79) and RIST (1-128) length rules. Design 2.1 uses
# ten asterisks; a per-process random 10-character token does the same job without being confusable with a user's real value
# (a passphrase that IS ten asterisks must stay a real value). Deviation D5, see archive/cycles-0-25:docs/cycle11-implementation-notes.md.
PLACEHOLDER = secrets.token_hex(5)


def saved() -> str:
    return PLACEHOLDER


def is_saved(value: Any) -> bool:
    return isinstance(value, str) and value == PLACEHOLDER


def public_view(item: dict[str, Any]) -> dict[str, Any]:
    """The unmodified legacy `public_config`: the passphrase key is dropped, `passphrase_set` added (design 3.4)."""
    return public_config(item)


# ------------------------------------------------------------------ names
def cr_name(source_id: str) -> str:
    slug = re.sub(r"-+", "-", re.sub(r"[^a-z0-9-]", "-", source_id.lower())).strip("-")[:40].strip("-")
    return f"ls-{slug + '-' if slug else ''}{hashlib.sha256(source_id.encode()).hexdigest()[:10]}"


def source_key(source_id: str) -> str:
    return hashlib.sha256(source_id.encode()).hexdigest()[:10]


# ------------------------------------------------------------------ type check (4.2 unmappable items, 4.5 D1-D3b)
def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def storable_problem(item: dict[str, Any]) -> str | None:
    """None when the CRD can hold the (full, legacy-shaped) dict, else the 400 text of the documented deviation."""
    source_id = item.get("id")
    if not isinstance(source_id, str) or not source_id:
        return "stream id must be text"
    if len(source_id) > MAX_ID:
        return f"stream id is longer than {MAX_ID} characters"                                    # D1
    for key in ("name", "url", "interface"):
        value = item.get(key, "")
        if not isinstance(value, str):
            return "interface must be text" if key == "interface" else f"{key} must be text"       # D3b
        if len(value) > MAX_TEXT[key]:
            return f"{key} is longer than {MAX_TEXT[key]} characters"
    if item.get("link_mode", "caller") not in ("caller", "listener"):
        return "connection mode must be caller or listener"
    if not isinstance(item.get("passphrase", ""), str):
        return "passphrase must be text"
    if not isinstance(item.get("psi_profile", "atsc"), str):
        return "psi_profile must be text"
    for key in BOOL_FIELDS:
        if key in item and type(item[key]) is not bool:
            return f"{key} must be true or false"
    for key in INT_FIELDS + FLOAT_FIELDS:
        if key not in item:
            continue
        value = item[key]
        if not _is_number(value):
            return f"{key} must be a whole number" if key in INT_FIELDS else f"{key} must be a finite number"
        if isinstance(value, float) and not math.isfinite(value):
            return f"{key} must be a finite number"                                              # D3
        if key in INT_FIELDS:
            if isinstance(value, float) and not value.is_integer():
                return f"{key} must be a whole number"                                           # D2
            if not -INT64 <= int(value) < INT64:
                return f"{key} is out of range"
    return None


# ------------------------------------------------------------------ item <-> spec
def full_item(item: dict[str, Any]) -> dict[str, Any]:
    """The legacy dict with all defaults applied, in StreamConfig order (what `asdict(StreamConfig(**item))` returns)."""
    from dataclasses import asdict
    return asdict(StreamConfig(**item))


def to_spec(item: dict[str, Any], position: int, secret_name: str | None) -> dict[str, Any]:
    """item: a full legacy dict that passed `storable_problem`. secret_name: the Secret name iff a passphrase is set."""
    link: dict[str, Any] = {
        "mode": item["link_mode"],
        "latencyMs": int(item["srt_latency_ms"]),
        "encryptionBits": int(item["encryption_bits"]),
        "ristBufferMs": int(item["rist_buffer_ms"]),
    }
    if secret_name:
        link["passphraseSecretRef"] = {"name": secret_name}
    spec = {
        "sourceId": item["id"],
        "displayName": item["name"],
        "url": item["url"],
        "interface": item["interface"],
        "enabled": item["enabled"],
        "expectedBitrateBps": int(item["expected_bitrate_bps"]),
        "captureSeconds": int(item["capture_seconds"]),
        "position": position,
        "limits": {
            "bitrateTolerancePercent": float(item["bitrate_tolerance_percent"]),
            "dfMs": float(item["df_limit_ms"]),
            "pcrJitterMs": float(item["pcr_jitter_limit_ms"]),
            "pcrAccuracyAlarm": item["pcr_accuracy_alarm"],
        },
        "link": link,
    }
    if HAS_TR and float(item.get("pcr_repetition_limit_ms", 40.0)) != TR_DEFAULTS["pcr_repetition_limit_ms"]:
        spec["limits"]["pcrRepetitionLimitMs"] = float(item["pcr_repetition_limit_ms"])
    if HAS_TR and item.get("psi_profile", "atsc") != TR_DEFAULTS["psi_profile"]:
        spec["limits"]["psiProfile"] = item["psi_profile"]
    return spec


def from_spec(spec: dict[str, Any], make_saved: Callable[[], str] = saved) -> dict[str, Any]:
    """Legacy-shaped full dict from a CR spec. Passphrase: `make_saved()` when a Secret is referenced, else "".
    Float fields come back as float, integer fields as int (design 3.1 number types)."""
    limits, link = spec.get("limits") or {}, spec.get("link") or {}
    ref = (link.get("passphraseSecretRef") or {}).get("name")
    item = {
        "id": spec["sourceId"],
        "name": spec.get("displayName", ""),
        "url": spec.get("url", ""),
        "interface": spec.get("interface", ""),
        "enabled": spec.get("enabled", True),
        "expected_bitrate_bps": int(spec.get("expectedBitrateBps", 0)),
        "bitrate_tolerance_percent": float(limits.get("bitrateTolerancePercent", 15.0)),
        "capture_seconds": int(spec.get("captureSeconds", 60)),
        "df_limit_ms": float(limits.get("dfMs", 50.0)),
        "pcr_jitter_limit_ms": float(limits.get("pcrJitterMs", 25.0)),
        "pcr_accuracy_alarm": limits.get("pcrAccuracyAlarm", True),
        "srt_latency_ms": int(link.get("latencyMs", 0)),
        "link_mode": link.get("mode", "caller"),
        "passphrase": make_saved() if ref else "",
        "encryption_bits": int(link.get("encryptionBits", 0)),
        "rist_buffer_ms": int(link.get("ristBufferMs", 0)),
    }
    if HAS_TR:
        item["pcr_repetition_limit_ms"] = float(limits.get("pcrRepetitionLimitMs", TR_DEFAULTS["pcr_repetition_limit_ms"]))
        item["psi_profile"] = limits.get("psiProfile", TR_DEFAULTS["psi_profile"])
    return item


def values_equal(a: Any, b: Any) -> bool:
    """Deep equality where numbers compare numerically (15 == 15.0) and booleans stay distinct from numbers."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(values_equal(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(values_equal(x, y) for x, y in zip(a, b))
    if _is_number(a) and _is_number(b):
        return a == b
    return type(a) is type(b) and a == b


def public_equal(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Compare two legacy-shaped dicts on their public fields plus passphrase presence."""
    for key in PUBLIC_KEYS:
        if not values_equal(a.get(key), b.get(key)):
            return False
    return bool(a.get("passphrase")) == bool(b.get("passphrase"))


def differing_fields(a: dict[str, Any], b: dict[str, Any]) -> list[str]:
    """Names (never values) of the public fields in which two legacy-shaped dicts differ."""
    names = [key for key in PUBLIC_KEYS if not values_equal(a.get(key), b.get(key))]
    if bool(a.get("passphrase")) != bool(b.get("passphrase")):
        names.append("passphrase_set")
    return names


def assign_positions(ids: list[str], existing: dict[str, int]) -> dict[str, int]:
    """Walk the legacy order: keep an existing position when it is greater than the last assigned one, else last+1
    (appends and deletes cost no extra writes; a reorder renumbers only what is needed)."""
    out: dict[str, int] = {}
    last = -1
    for source_id in ids:
        current = existing.get(source_id)
        if current is not None and current > last:
            out[source_id] = current
        else:
            out[source_id] = last + 1
        last = out[source_id]
    return out


# ------------------------------------------------------------------ objects
def engine_of(obj: dict[str, Any]) -> str:
    return ((obj.get("metadata") or {}).get("annotations") or {}).get(A_ENGINE) or "legacy"


def cr_body(item: dict[str, Any], position: int, namespace: str, manager: str, engine: str | None = None,
            passphrase_generation: int | None = None, secret_name: str | None = None,
            record: str | None = None) -> dict[str, Any]:
    name = cr_name(item["id"])
    metadata: dict[str, Any] = {
        "name": name, "namespace": namespace,
        "labels": {L_SOURCE_KEY: source_key(item["id"]), L_MANAGED_BY: manager},
    }
    annotations: dict[str, str] = {}
    if engine:
        annotations[A_ENGINE] = engine
    if record:                                       # None (mirror mode, follower) keeps the body byte-identical to before
        annotations[A_RECORD] = record
    if passphrase_generation is not None:
        annotations[A_PASSPHRASE_GEN] = str(passphrase_generation)
    if annotations:
        metadata["annotations"] = annotations
    return {"apiVersion": API_VERSION, "kind": KIND, "metadata": metadata,
            "spec": to_spec(item, position, secret_name or (name if item.get("passphrase") else None))}


def secret_body(name: str, namespace: str, key: str, manager: str, owner_uid: str | None, passphrase: str,
                owner_name: str | None = None) -> dict[str, Any]:
    metadata: dict[str, Any] = {
        "name": name, "namespace": namespace,
        "labels": {L_COMPONENT: COMPONENT_PASSPHRASE, L_SOURCE_KEY: key, L_MANAGED_BY: manager},
    }
    if owner_uid:
        metadata["ownerReferences"] = [{"apiVersion": API_VERSION, "kind": KIND, "name": owner_name or name, "uid": owner_uid,
                                        "controller": False, "blockOwnerDeletion": False}]
    return {"apiVersion": "v1", "kind": "Secret", "type": "Opaque", "metadata": metadata,
            "data": {"passphrase": base64.b64encode(passphrase.encode()).decode()}}
