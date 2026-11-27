"""The two facts the gateway needs about a LiveSource: its object name (derived from the source id) and its engine annotation.

Copy of the relevant functions of source_registry.crmap (no shared library exists yet; libs/si-common is planned). The name derivation is
part of the CRD contract (docs/design/cycle11-source-registry.md section 3.1) and the unit tests of both services pin the same vectors.
"""
from __future__ import annotations

import hashlib
import re
from typing import Any

GROUP = "streaminsight.io"
VERSION = "v1alpha1"
PLURAL = "livesources"
A_ENGINE = "streaminsight.io/engine"


def cr_name(source_id: str) -> str:
    slug = re.sub(r"-+", "-", re.sub(r"[^a-z0-9-]", "-", source_id.lower())).strip("-")[:40].strip("-")
    return f"ls-{slug + '-' if slug else ''}{hashlib.sha256(source_id.encode()).hexdigest()[:10]}"


def engine_of(obj: dict[str, Any]) -> str:
    return ((obj.get("metadata") or {}).get("annotations") or {}).get(A_ENGINE) or "legacy"
