"""Cycle 25: the PES timing table of an offline analysis (stored as one compressed column blob per PID).

Pure helpers shared by the monolith API (app.py) and the ts-analysis service: `public_result` strips the blobs from the analysis
JSON, `table` decodes one PID. The table itself is built by `pesbuild.build_pes_table` during `analyze_file`.
"""
from __future__ import annotations

import base64
import copy
import json
import zlib
from typing import Any

ENCODING = "zlib+base64/json-columns"
NO_TABLE = "no PES table for this analysis; re-analyze the file"


def encode(columns: dict[str, Any]) -> dict[str, Any]:
    raw = json.dumps(columns, separators=(",", ":")).encode()
    return {"encoding": ENCODING, "raw_bytes": len(raw), "blob": base64.b64encode(zlib.compress(raw, 6)).decode("ascii")}


def decode(data: dict[str, Any]) -> dict[str, Any]:
    if data.get("encoding") != ENCODING:
        raise ValueError("unknown PES table encoding")
    return json.loads(zlib.decompress(base64.b64decode(data["blob"])))


def public_result(result: dict[str, Any] | None) -> dict[str, Any] | None:
    """Copy of an analysis result with the PES table blobs replaced by their size (`GET /api/analysis/{id}`)."""
    if not isinstance(result, dict) or not isinstance(result.get("pes_table"), dict):
        return result
    out = dict(result)
    table = copy.copy(result["pes_table"])
    table["pids"] = {pid: {**{k: v for k, v in meta.items() if k != "data"},
                           "data": {k: v for k, v in (meta.get("data") or {}).items() if k != "blob"}}
                     for pid, meta in (result["pes_table"].get("pids") or {}).items()}
    out["pes_table"] = table
    return out


def table(result: dict[str, Any] | None, pid: int) -> dict[str, Any]:
    """The decoded rows of one PID. KeyError when the analysis has no table (or not this PID), ValueError on a bad encoding."""
    pes = (result or {}).get("pes_table")
    meta = (pes or {}).get("pids", {}).get(str(pid)) if pes else None
    if meta is None or not meta.get("data"):
        raise KeyError(NO_TABLE)
    columns = decode(meta["data"])
    codes = columns.pop("codes", {})
    return {"pid": pid, "kind": meta.get("kind"), "meta": {k: v for k, v in meta.items() if k != "data"},
            "columns": columns, "codes": codes}
