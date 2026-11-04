"""NATS request-reply commands to probe pods (design 5.2, api/probe-cmd.schema.json).

Subject `si.v1.probe.cmd.<source_id>.<verb>` (core NATS, never JetStream). Request: headers Si-Request-Id, Si-Timeout-Ms; JSON body
{"v": 1, "args": {...}}. Reply: JSON {"ok": true, "result": ...} / {"ok": false, "status": 400, "error": "<legacy text>"}, or a binary
reply (thumbnail) with headers Si-Content-Type, Si-Status and Si-Header-<Name> copied to HTTP headers.
`Bus` is the seam the unit tests fake; `NatsBus` is the nats-py implementation (a private event loop in a daemon thread).
"""
from __future__ import annotations

import asyncio
import json
import threading
import uuid
from dataclasses import dataclass, field
from typing import Any, Protocol

SUBJECT_PREFIX = "si.v1.probe.cmd"
VERBS = {  # verb -> timeout seconds (design 5.2 table)
    "thumbnail": 5.0, "pidstats": 10.0, "capture": 70.0, "record_start": 70.0, "record_stop": 70.0, "trigger_arm": 10.0,
    "trigger_disarm": 10.0, "bitrate_history": 10.0, "srt_report": 10.0, "clear_history": 10.0, "in_use": 2.0, "state": 2.0,
}
NO_RESPONDERS_TEXT = "receiver is starting or restarting; retry shortly"
TIMEOUT_TEXT = "receiver command timed out"
BUS_DOWN_TEXT = "probe command bus is unavailable; try again"
MAX_PAYLOAD_TEXT = "thumbnail too large"


class NoResponders(Exception):
    """Nobody subscribes to the subject (the server answers at once with status 503)."""


class BusTimeout(Exception):
    pass


class BusUnavailable(Exception):
    pass


@dataclass
class Reply:
    headers: dict[str, str] = field(default_factory=dict)
    data: bytes = b""


class Bus(Protocol):
    def request(self, subject: str, payload: bytes, headers: dict[str, str], timeout: float) -> Reply: ...


def valid_subject_token(source_id: str) -> bool:
    return bool(source_id) and not any(c in source_id for c in ".*> \t\r\n\0")


def subject(source_id: str, verb: str) -> str:
    return f"{SUBJECT_PREFIX}.{source_id}.{verb}"


def encode(args: dict[str, Any] | None) -> bytes:
    return json.dumps({"v": 1, "args": args or {}}, separators=(",", ":"), default=str).encode()


@dataclass
class Result:
    """A decoded reply. `binary` replies carry the payload in `body`; JSON replies a `result`."""
    ok: bool
    status: int = 200
    result: Any = None
    error: str = ""
    body: bytes = b""
    content_type: str = ""
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def binary(self) -> bool:
        return bool(self.content_type)


def decode(reply: Reply) -> Result:
    if "Si-Content-Type" in reply.headers:
        extra = {k[len("Si-Header-"):]: v for k, v in reply.headers.items() if k.startswith("Si-Header-")}
        return Result(True, int(reply.headers.get("Si-Status", "200")), body=reply.data, content_type=reply.headers["Si-Content-Type"],
                      headers=extra)
    try:
        doc = json.loads(reply.data or b"{}")
    except ValueError:
        return Result(False, 500, error="invalid reply from the probe")
    if not isinstance(doc, dict):
        return Result(False, 500, error="invalid reply from the probe")
    if doc.get("ok") is True:
        return Result(True, 200, result=doc.get("result"))
    return Result(False, int(doc.get("status") or 400), error=str(doc.get("error") or "probe command failed"))


def call(bus: Bus, source_id: str, verb: str, args: dict[str, Any] | None = None, timeout: float | None = None) -> Result:
    """One command. Raises NoResponders / BusTimeout / BusUnavailable; the HTTP layer maps them to the legacy texts."""
    seconds = timeout if timeout is not None else VERBS[verb]
    headers = {"Si-Request-Id": uuid.uuid4().hex, "Si-Timeout-Ms": str(int(seconds * 1000))}
    return decode(bus.request(subject(source_id, verb), encode(args), headers, seconds))


class NatsBus:
    """nats-py behind a synchronous call: the HTTP handlers are threads."""

    def __init__(self, url: str, connector: Any = None) -> None:
        self.url = url
        self._connector = connector
        self._loop = asyncio.new_event_loop()
        self._nc: Any = None
        self._lock: asyncio.Lock | None = None
        self._thread = threading.Thread(target=self._loop.run_forever, name="nats-loop", daemon=True)
        self._thread.start()

    async def _connect(self) -> Any:
        if self._nc is not None and getattr(self._nc, "is_connected", True):
            return self._nc
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if self._nc is None or not getattr(self._nc, "is_connected", True):
                if self._connector is not None:
                    self._nc = await self._connector()
                else:
                    import nats
                    self._nc = await nats.connect(self.url, connect_timeout=2, max_reconnect_attempts=-1, reconnect_time_wait=1,
                                                  name="probe-gateway")
            return self._nc

    async def _request(self, subj: str, payload: bytes, headers: dict[str, str], timeout: float) -> Reply:
        import nats.errors as errors
        try:
            nc = await self._connect()
            msg = await nc.request(subj, payload, timeout=timeout, headers=headers)
        except errors.NoRespondersError as exc:
            raise NoResponders() from exc
        except (errors.TimeoutError, asyncio.TimeoutError) as exc:
            raise BusTimeout() from exc
        except errors.MaxPayloadError as exc:
            raise BusUnavailable() from exc
        except (errors.Error, OSError) as exc:                                   # connection closed, no servers, auth ...
            raise BusUnavailable() from exc
        return Reply(dict(msg.headers or {}), bytes(msg.data))

    def request(self, subj: str, payload: bytes, headers: dict[str, str], timeout: float) -> Reply:
        future = asyncio.run_coroutine_threadsafe(self._request(subj, payload, headers, timeout), self._loop)
        try:
            return future.result(timeout + 3)
        except TimeoutError as exc:                                              # concurrent.futures.TimeoutError
            future.cancel()
            raise BusTimeout() from exc

    def connected(self) -> bool:
        return self._nc is not None and getattr(self._nc, "is_connected", False)

    def close(self) -> None:
        if self._nc is not None:
            asyncio.run_coroutine_threadsafe(self._nc.close(), self._loop).result(5)
        self._loop.call_soon_threadsafe(self._loop.stop)
