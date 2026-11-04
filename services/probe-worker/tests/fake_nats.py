"""A small in-process NATS server for the unit tests: core pub/sub routing between real nats-py clients (wildcards, request-reply,
"no responders" 503 status), plus just enough JetStream to answer `js.publish` with a PubAck (2 minute `Nats-Msg-Id` duplicate window) and to
serve the last message of a KV stream (`$JS.API.STREAM.MSG.GET.KV_<bucket>`).

It is NOT nats-server (no binary is available offline): it proves the nats-py wiring (headers, ids, acks, retries, request-reply, the
reconnect behaviour of the client) and not JetStream semantics. Failure injection: `blackhole()` (reads and ignores everything, so PINGs go
unanswered), `drop_acks`, `kick()` (closes every client connection), `stop()` / `restart()` on the same port.
"""
from __future__ import annotations

import asyncio
import base64
import json
import threading
import time
from dataclasses import dataclass, field
from typing import Any


def subject_matches(pattern: str, subject: str) -> bool:
    p, s = pattern.split("."), subject.split(".")
    for i, token in enumerate(p):
        if token == ">":
            return len(s) > i
        if i >= len(s) or (token != "*" and token != s[i]):
            return False
    return len(p) == len(s)


@dataclass
class Client:
    writer: asyncio.StreamWriter
    no_responders: bool = False
    headers: bool = False
    subs: dict[str, tuple[str, int]] = field(default_factory=dict)       # sid -> (pattern, remaining or 0)


class FakeNats:
    JS_SUBJECTS = ("si.v1.telemetry.", "si.v1.alarm.", "si.v1.scte35.", "$KV.")

    def __init__(self, port: int = 0, max_payload: int = 1048576) -> None:
        self.port, self.max_payload = port, max_payload
        self.published: list[dict[str, Any]] = []          # accepted JetStream messages (duplicates excluded)
        self.js_attempts = 0                               # every JetStream publish seen (including duplicates)
        self.seen_ids: set[str] = set()
        self.kv_last: dict[str, tuple[int, bytes]] = {}    # subject -> (seq, data)
        self.drop_acks = False
        self.fail_acks = 0                                 # next N JetStream publishes get an error PubAck
        self.black = False
        self.clients: list[Client] = []
        self.loop = asyncio.new_event_loop()
        self.server: asyncio.AbstractServer | None = None
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self._start()

    # ------------------------------------------------------------------ lifecycle
    def _start(self) -> None:
        async def go() -> None:
            self.server = await asyncio.start_server(self._client, "127.0.0.1", self.port)
            self.port = self.server.sockets[0].getsockname()[1]
        asyncio.run_coroutine_threadsafe(go(), self.loop).result(5)

    @property
    def url(self) -> str:
        return f"nats://127.0.0.1:{self.port}"

    def kick(self) -> None:
        async def go() -> None:
            for client in list(self.clients):
                client.writer.close()
        asyncio.run_coroutine_threadsafe(go(), self.loop).result(3)

    def stop(self) -> None:
        """Close the listener and every connection (the port stays reserved for `restart`)."""
        async def go() -> None:
            if self.server is not None:
                self.server.close()
            for client in list(self.clients):
                client.writer.close()
            if self.server is not None:
                try:
                    await asyncio.wait_for(self.server.wait_closed(), 1.0)
                except asyncio.TimeoutError:
                    pass
                self.server = None
        asyncio.run_coroutine_threadsafe(go(), self.loop).result(5)

    def restart(self) -> None:
        self._start()

    def close(self) -> None:
        self.stop()
        self.loop.call_soon_threadsafe(self.loop.stop)

    def blackhole(self, on: bool = True) -> None:
        self.black = on

    # ------------------------------------------------------------------ helpers for tests
    def messages(self, prefix: str = "") -> list[dict[str, Any]]:
        return [m for m in self.published if m["subject"].startswith(prefix)]

    def docs(self, prefix: str) -> list[dict[str, Any]]:
        return [json.loads(m["payload"]) for m in self.messages(prefix)]

    # ------------------------------------------------------------------ protocol
    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        client = Client(writer)
        self.clients.append(client)
        info = {"server_id": "FAKE", "server_name": "fake", "version": "2.10.0", "proto": 1, "headers": True,
                "max_payload": self.max_payload, "jetstream": True, "host": "127.0.0.1", "port": self.port}
        writer.write(f"INFO {json.dumps(info)}\r\n".encode())
        try:
            while True:
                line = (await reader.readline()).decode().rstrip("\r\n")
                if not line:
                    break
                op, *args = line.split(" ")
                op = op.upper()
                if op in ("PUB", "HPUB"):
                    has_headers = op == "HPUB"
                    nbytes = int(args[-1])
                    hdr_len = int(args[-2]) if has_headers else 0
                    raw = await reader.readexactly(nbytes + 2)
                    if self.black:
                        continue
                    subject = args[0]
                    reply = args[1] if len(args) == (4 if has_headers else 3) else ""
                    await self._route(client, subject, reply, raw[:-2][:hdr_len], raw[:-2][hdr_len:])
                    continue
                if self.black:
                    continue
                if op == "CONNECT":
                    opts = json.loads(" ".join(args) or "{}")
                    client.no_responders = bool(opts.get("no_responders"))
                    client.headers = bool(opts.get("headers"))
                elif op == "PING":
                    writer.write(b"PONG\r\n")
                elif op == "SUB":
                    client.subs[args[-1]] = (args[0], 0)
                elif op == "UNSUB":
                    client.subs.pop(args[0], None)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            if client in self.clients:
                self.clients.remove(client)
            writer.close()

    @staticmethod
    def _deliver(client: Client, sid: str, subject: str, reply: str, headers: bytes, payload: bytes) -> None:
        if headers:
            head = f"HMSG {subject} {sid} {reply + ' ' if reply else ''}{len(headers)} {len(headers) + len(payload)}\r\n"
            client.writer.write(head.encode() + headers + payload + b"\r\n")
        else:
            head = f"MSG {subject} {sid} {reply + ' ' if reply else ''}{len(payload)}\r\n"
            client.writer.write(head.encode() + payload + b"\r\n")

    async def _route(self, sender: Client, subject: str, reply: str, headers: bytes, payload: bytes) -> None:
        hdr = dict(h.split(": ", 1) for h in headers.decode().split("\r\n")[1:] if ": " in h)
        if subject.startswith("$JS.API.STREAM.MSG.GET.KV_"):
            await self._kv_get(sender, subject, reply, payload)
            return
        if subject.startswith(self.JS_SUBJECTS) and reply:
            self._jetstream(sender, subject, reply, hdr, payload)
            await sender.writer.drain()
            return
        delivered = 0
        for client in list(self.clients):
            for sid, (pattern, _) in list(client.subs.items()):
                if subject_matches(pattern, subject):
                    self._deliver(client, sid, subject, reply, headers, payload)
                    delivered += 1
            await client.writer.drain()
        if not delivered and reply and sender.no_responders and sender.headers:
            status = b"NATS/1.0 503\r\n\r\n"
            for sid, (pattern, _) in list(sender.subs.items()):
                if subject_matches(pattern, reply):
                    self._deliver(sender, sid, reply, "", status, b"")
            await sender.writer.drain()

    def _jetstream(self, sender: Client, subject: str, reply: str, hdr: dict[str, str], payload: bytes) -> None:
        self.js_attempts += 1
        if self.drop_acks:
            return
        if self.fail_acks > 0:
            self.fail_acks -= 1
            ack = {"error": {"code": 503, "err_code": 10077, "description": "injected failure"}}
        else:
            msg_id = hdr.get("Nats-Msg-Id")
            duplicate = bool(msg_id and msg_id in self.seen_ids)
            if msg_id:
                self.seen_ids.add(msg_id)
            if duplicate:
                ack = {"stream": "FAKE", "seq": len(self.published), "duplicate": True}
            else:
                self.published.append({"subject": subject, "msg_id": msg_id, "headers": hdr, "payload": payload, "at": time.time()})
                seq = len(self.published)
                if subject.startswith("$KV."):
                    self.kv_last[subject] = (seq, payload)
                ack = {"stream": "FAKE", "seq": seq}
        body = json.dumps(ack).encode()
        for sid, (pattern, _) in list(sender.subs.items()):
            if subject_matches(pattern, reply):
                self._deliver(sender, sid, reply, "", b"", body)

    async def _kv_get(self, sender: Client, subject: str, reply: str, payload: bytes) -> None:
        wanted = json.loads(payload or b"{}").get("last_by_subj", "")
        if wanted in self.kv_last:
            seq, data = self.kv_last[wanted]
            doc = {"type": "io.nats.jetstream.api.v1.stream_msg_get_response",
                   "message": {"subject": wanted, "seq": seq, "data": base64.b64encode(data).decode(), "time": "2026-01-01T00:00:00Z"}}
        else:
            doc = {"type": "io.nats.jetstream.api.v1.stream_msg_get_response",
                   "error": {"code": 404, "err_code": 10037, "description": "no message found"}}
        body = json.dumps(doc).encode()
        for sid, (pattern, _) in list(sender.subs.items()):
            if subject_matches(pattern, reply):
                self._deliver(sender, sid, reply, "", b"", body)
        await sender.writer.drain()
