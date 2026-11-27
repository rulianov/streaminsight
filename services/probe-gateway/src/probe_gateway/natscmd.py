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
from typing import Any, Callable, Protocol

SUBJECT_PREFIX = "si.v1.probe.cmd"
VERBS = {  # verb -> timeout seconds (design 5.2 table)
    "thumbnail": 5.0, "pidstats": 10.0, "capture": 70.0, "record_start": 70.0, "record_stop": 70.0, "trigger_arm": 10.0,
    "trigger_disarm": 10.0, "bitrate_history": 10.0, "srt_report": 10.0, "clear_history": 10.0, "in_use": 2.0, "state": 2.0,
}
# Cycle 30 (design section 5): the group verbs and subjects the gateway speaks. ONE table, so the contract with probe-worker (WP3) is
# reconciled in one place. Per-source verbs go through `call` on si.v1.probe.cmd.<source_id>.<verb> (same envelope as VERBS); the
# scatter-gather subjects are core NATS requests answered by every member that joined the group (never JetStream).
GROUP_VERBS = {  # verb -> timeout seconds
    "group_start": 70.0, "group_stop": 70.0, "group_buffer": 70.0, "group_arm": 10.0, "group_disarm": 10.0,
}
GROUP_SUBJECT_PREFIX = "si.v1.capture.group"
GROUP_SCATTER = {  # op -> subject suffix after <gid>.
    "stop": "stop", "disarm": "disarm",
}
GROUP_GATHER_TIMEOUT_S = 3.0            # design 5.4: wait for `size` replies or 3 s
OLD_PROBE_STATUS, OLD_PROBE_ERROR = 404, "unknown probe command"   # an old probe answers this to a group verb
OLD_PROBE_TEXT = "{name} runs an older probe that cannot record in a group; update probe-worker"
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

    def gather(self, subject: str, payload: bytes, headers: dict[str, str], timeout: float,
               done: Callable[[list[Reply]], bool]) -> list[Reply]: ...


def valid_subject_token(source_id: str) -> bool:
    return bool(source_id) and not any(c in source_id for c in ".*> \t\r\n\0")


def subject(source_id: str, verb: str) -> str:
    return f"{SUBJECT_PREFIX}.{source_id}.{verb}"


def group_subject(group_id: str, op: str) -> str:
    return f"{GROUP_SUBJECT_PREFIX}.{group_id}.{GROUP_SCATTER[op]}"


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
    seconds = timeout if timeout is not None else {**VERBS, **GROUP_VERBS}[verb]
    headers = {"Si-Request-Id": uuid.uuid4().hex, "Si-Timeout-Ms": str(int(seconds * 1000))}
    return decode(bus.request(subject(source_id, verb), encode(args), headers, seconds))


def scatter(bus: Bus, group_id: str, op: str, args: dict[str, Any] | None = None, timeout: float = GROUP_GATHER_TIMEOUT_S) -> list[Result]:
    """Scatter-gather request on si.v1.capture.group.<gid>.<op>: every member of the group replies; waits until a reply says how many
    members there are (`size` in its result) and that many have answered, or `timeout`. No reply at all -> []; the caller decides."""
    headers = {"Si-Request-Id": uuid.uuid4().hex, "Si-Timeout-Ms": str(int(timeout * 1000))}

    def done(replies: list[Reply]) -> bool:
        results = [decode(r) for r in replies]
        sizes = [int(r.result["size"]) for r in results if r.ok and isinstance(r.result, dict) and str(r.result.get("size", "")).isdigit()]
        return bool(sizes) and len(results) >= max(sizes)

    return [decode(r) for r in bus.gather(group_subject(group_id, op), encode(args), headers, timeout, done)]


class NatsBus:
    """nats-py behind a synchronous call: the HTTP handlers are threads.

    1.1.0 (finding F-G1, docs/design/cycle12-probe-worker.md section 7): a client that is not connected (closed, reconnecting, nothing reachable
    yet) answers BusUnavailable at once instead of buffering the request until its timeout, and a request that timed out is followed by
    one PING/PONG round trip (`flush(1 s)`): if that fails the bus is down (503), otherwise the probe is slow (400 timeout).
    The connection is made, and retried every second, in the background (nats-py raises when the server is unreachable at start), and `ping_interval=10` / `max_outstanding_pings=2` mark a
    blackholed connection stale within about 30 s (nats-py defaults: 120 s / 2).
    """

    PING_INTERVAL_S = 10
    MAX_OUTSTANDING_PINGS = 2
    FLUSH_TIMEOUT_S = 1.0

    def __init__(self, url: str, connector: Any = None) -> None:
        self.url = url
        self._connector = connector
        self._loop = asyncio.new_event_loop()
        self._nc: Any = None
        self._lock: asyncio.Lock | None = None
        self._connecting = False
        self._thread = threading.Thread(target=self._loop.run_forever, name="nats-loop", daemon=True)
        self._thread.start()
        if connector is None:
            self._loop.call_soon_threadsafe(lambda: asyncio.ensure_future(self._background_connect()))

    @classmethod
    def connect_options(cls) -> dict[str, Any]:
        return {"connect_timeout": 2, "max_reconnect_attempts": -1, "reconnect_time_wait": 1,
                "ping_interval": cls.PING_INTERVAL_S, "max_outstanding_pings": cls.MAX_OUTSTANDING_PINGS, "name": "probe-gateway"}

    async def _background_connect(self) -> None:
        if self._connecting:
            return
        self._connecting = True
        try:
            import nats
            while self._nc is None:
                try:
                    self._nc = await nats.connect(self.url, **self.connect_options())
                except Exception:                                                # noqa: BLE001  (unreachable: keep trying, requests get 503)
                    self._nc = None
                    await asyncio.sleep(1.0)
        finally:
            self._connecting = False

    async def _client(self) -> Any:
        """The connected client, or BusUnavailable without waiting."""
        if self._connector is not None:                                          # tests: a prepared connection
            if self._nc is None or getattr(self._nc, "is_closed", False):
                if self._lock is None:
                    self._lock = asyncio.Lock()
                async with self._lock:
                    if self._nc is None or getattr(self._nc, "is_closed", False):
                        self._nc = await self._connector()
        nc = self._nc
        if nc is None or getattr(nc, "is_closed", False):
            if self._connector is None:
                self._nc = None                                                  # a closed client is replaced by a fresh connection
                asyncio.ensure_future(self._background_connect())
            raise BusUnavailable()
        if not getattr(nc, "is_connected", True):                                # reconnecting: nats-py would buffer the publish
            raise BusUnavailable()
        return nc

    async def _request(self, subj: str, payload: bytes, headers: dict[str, str], timeout: float) -> Reply:
        import nats.errors as errors
        nc = await self._client()
        try:
            msg = await nc.request(subj, payload, timeout=timeout, headers=headers)
        except errors.NoRespondersError as exc:
            raise NoResponders() from exc
        except (errors.TimeoutError, asyncio.TimeoutError) as exc:
            if not await self._alive(nc):
                raise BusUnavailable() from exc
            raise BusTimeout() from exc
        except errors.MaxPayloadError as exc:
            raise BusUnavailable() from exc
        except (errors.Error, OSError) as exc:                                   # connection closed, no servers, auth ...
            raise BusUnavailable() from exc
        return Reply(dict(msg.headers or {}), bytes(msg.data))

    async def _gather(self, subj: str, payload: bytes, headers: dict[str, str], timeout: float, done: Callable[[list[Reply]], bool]) -> list[Reply]:
        import nats.errors as errors
        nc = await self._client()
        inbox = nc.new_inbox()
        sub = await nc.subscribe(inbox)
        replies: list[Reply] = []
        try:
            await nc.publish(subj, payload, reply=inbox, headers=headers)
            deadline = self._loop.time() + timeout
            while not done(replies):
                left = deadline - self._loop.time()
                if left <= 0:
                    break
                try:
                    msg = await sub.next_msg(timeout=left)
                except (errors.TimeoutError, asyncio.TimeoutError):
                    break
                if (msg.headers or {}).get("Status") == "503" and not msg.data:      # no responders: nobody joined this group
                    break
                replies.append(Reply(dict(msg.headers or {}), bytes(msg.data)))
        except (errors.Error, OSError) as exc:
            raise BusUnavailable() from exc
        finally:
            try:
                await sub.unsubscribe()
            except Exception:                                                    # noqa: BLE001
                pass
        return replies

    def gather(self, subj: str, payload: bytes, headers: dict[str, str], timeout: float, done: Callable[[list[Reply]], bool]) -> list[Reply]:
        future = asyncio.run_coroutine_threadsafe(self._gather(subj, payload, headers, timeout, done), self._loop)
        try:
            return future.result(timeout + 3)
        except TimeoutError as exc:
            future.cancel()
            raise BusTimeout() from exc

    async def _alive(self, nc: Any) -> bool:
        """One PING/PONG round trip after a timeout: a dead (blackholed) connection cannot answer it."""
        flush = getattr(nc, "flush", None)
        if flush is None:
            return True
        try:
            await flush(timeout=self.FLUSH_TIMEOUT_S)
        except Exception:                                                        # noqa: BLE001  (timeout, closed, reset)
            return False
        return bool(getattr(nc, "is_connected", True))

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
            try:
                asyncio.run_coroutine_threadsafe(self._nc.close(), self._loop).result(5)
            except Exception:                                                    # noqa: BLE001
                pass
        self._loop.call_soon_threadsafe(self._loop.stop)
