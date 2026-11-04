"""Anti-entropy, bridge side (design 3.4): alarm-service sends its per-block digest; the bridge compares it with SQLite and
publishes one `sync` message per mismatched id block. The request arrives on a core NATS subject (never in a stream)."""
from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class ResyncRequest:
    request_id: str
    floor_ts: float
    upto_id: int
    applied_seq: int
    digest: dict[int, tuple[int, int]] = field(default_factory=dict)      # block -> (count, sum(trunc(ts*1e6)))


def parse_request(raw: bytes) -> ResyncRequest:
    """Strict validation (schema: api/events/resync.request.schema.json). ValueError on anything malformed."""
    try:
        d = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"bad JSON: {exc}") from exc
    if not isinstance(d, dict):
        raise ValueError("request must be an object")
    rid = d.get("request_id")
    if not isinstance(rid, str) or not rid or len(rid) > 128 or "/" in rid or " " in rid:
        raise ValueError("request_id must be a short string without '/' or spaces")
    for name in ("floor_ts",):
        if not isinstance(d.get(name), (int, float)) or isinstance(d.get(name), bool):
            raise ValueError(f"{name} must be a number")
    for name in ("upto_id", "applied_seq"):
        if type(d.get(name)) is not int or d[name] < 0:
            raise ValueError(f"{name} must be a non-negative integer")
    digest = d.get("digest")
    if not isinstance(digest, dict):
        raise ValueError("digest must be an object")
    parsed: dict[int, tuple[int, int]] = {}
    for key, value in digest.items():
        if not (isinstance(value, list) and len(value) == 2 and all(type(v) is int for v in value)):
            raise ValueError("digest values must be [count, sum] integer pairs")
        parsed[int(key)] = (value[0], value[1])
    return ResyncRequest(rid, float(d["floor_ts"]), d["upto_id"], d["applied_seq"], parsed)


class ResyncQueue:
    """Holds at most one pending request (the newest wins): the service re-asks every period anyway."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.pending: ResyncRequest | None = None

    def put(self, request: ResyncRequest) -> None:
        with self.lock:
            self.pending = request

    def take(self) -> ResyncRequest | None:
        with self.lock:
            request, self.pending = self.pending, None
            return request


def mismatched_blocks(local: dict[int, tuple[int, int]], remote: dict[int, tuple[int, int]]) -> list[int]:
    """Blocks whose (count, sum) differ; a block present on one side only counts as (0, 0) on the other."""
    zero = (0, 0)
    return sorted(b for b in set(local) | set(remote) if local.get(b, zero) != remote.get(b, zero))


def accepted_reply(window_start_ts: float) -> bytes:
    return json.dumps({"accepted": True, "window_start_ts": window_start_ts}).encode()


def rejected_reply(error: str) -> bytes:
    return json.dumps({"accepted": False, "error": error[:200]}).encode()


def reply_for(raw: bytes, queue: ResyncQueue, window_start_ts: float) -> tuple[bytes, ResyncRequest | None]:
    try:
        request = parse_request(raw)
    except ValueError as exc:
        return rejected_reply(str(exc)), None
    queue.put(request)
    return accepted_reply(window_start_ts), request


Json = Any
