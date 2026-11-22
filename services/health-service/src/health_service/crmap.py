"""A COPY of the two source-registry functions the legacy `/api/status` composition needs (design 7.1): `from_spec` (LiveSource spec -> legacy-shaped
dict) and `public_view` (the unmodified legacy `public_config`). tests/test_crmap.py compares the output with `source_registry.crmap` on a grid of specs
when the source-registry package is importable, so a change of the mapping there fails here."""
from __future__ import annotations

from typing import Any


def _has_tr101290_settings() -> bool:
    """True when the pinned streamscope baseline has the cycle 23 TR 101 290 input settings (BASELINE 1eab3b9 does not)."""
    try:
        from streamscope.monitor import StreamConfig
    except ImportError:
        return False
    return "psi_profile" in StreamConfig.__dataclass_fields__


def _saved() -> str:
    return "<saved>"


def from_spec(spec: dict[str, Any]) -> dict[str, Any]:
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
        "passphrase": _saved() if ref else "",
        "encryption_bits": int(link.get("encryptionBits", 0)),
        "rist_buffer_ms": int(link.get("ristBufferMs", 0)),
    }
    if _has_tr101290_settings():  # same rule as source_registry.crmap (HAS_TR)
        item["pcr_repetition_limit_ms"] = float(limits.get("pcrRepetitionLimitMs", 40.0))
        item["psi_profile"] = limits.get("psiProfile", "atsc")
    return item


def public_view(item: dict[str, Any]) -> dict[str, Any]:
    """The unmodified legacy `public_config` (streamscope.monitor, installed from the baseline in the image)."""
    from streamscope.monitor import public_config
    return public_config(item)


def public_config(spec: dict[str, Any]) -> dict[str, Any]:
    return public_view(from_spec(spec))
