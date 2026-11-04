"""LiveSource spec -> legacy StreamConfig dict (read direction only).

Copy of `source_registry.crmap.from_spec` (cycle 11; there is no shared library yet, libs/si-common is planned) with the passphrase
supplied by the caller instead of a placeholder. A unit test asserts identical results on the cycle 11 property corpus, and the CR name
derivation is pinned to the registry's vectors.
"""
from __future__ import annotations

import hashlib
import re
from typing import Any

GROUP = "streaminsight.io"
A_ENGINE = "streaminsight.io/engine"


def cr_name(source_id: str) -> str:
    slug = re.sub(r"-+", "-", re.sub(r"[^a-z0-9-]", "-", source_id.lower())).strip("-")[:40].strip("-")
    return f"ls-{slug + '-' if slug else ''}{hashlib.sha256(source_id.encode()).hexdigest()[:10]}"


def passphrase_ref(spec: dict[str, Any]) -> str | None:
    """Name of the Secret that holds the passphrase, or None."""
    return ((spec.get("link") or {}).get("passphraseSecretRef") or {}).get("name") or None


def spec_to_legacy(spec: dict[str, Any], passphrase: str = "") -> dict[str, Any]:
    """Legacy-shaped full dict from a CR spec. Float fields come back as float, integer fields as int. KeyError('sourceId') if absent."""
    limits, link = spec.get("limits") or {}, spec.get("link") or {}
    return {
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
        "passphrase": passphrase if passphrase_ref(spec) else "",
        "encryption_bits": int(link.get("encryptionBits", 0)),
        "rist_buffer_ms": int(link.get("ristBufferMs", 0)),
    }
