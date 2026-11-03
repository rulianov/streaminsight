"""A tiny in-process NATS server: just enough of the protocol for nats-py's js.publish (INFO/CONNECT/PING/SUB/UNSUB/HPUB/PUB).
It answers each publish like a JetStream stream with a 2 minute duplicate window: PubAck {"stream","seq"[, "duplicate":true]}.
It is NOT nats-server: it proves the nats-py wiring (headers, Nats-Msg-Id, ack handling), not JetStream semantics."""
from __future__ import annotations

import asyncio
import json
import threading
from typing import Any


class FakeNats:
    def __init__(self, stream: str = "EVENTS", subjects: tuple[str, ...] = ("si.v1.scte35.", "si.v1.analysis.")) -> None:
        self.stream, self.subjects = stream, subjects
        self.messages: list[dict[str, Any]] = []          # every accepted (non duplicate) message
        self.publishes = 0
        self.seen: set[str] = set()
        self.no_stream = False                             # True: behave like a missing stream ("no responders" is emulated by 503 status)
        self.loop = asyncio.new_event_loop()
        self.server: Any = None
        self.port = 0
        started = threading.Event()

        def run() -> None:
            asyncio.set_event_loop(self.loop)
            self.server = self.loop.run_until_complete(asyncio.start_server(self._client, "127.0.0.1", 0))
            self.port = self.server.sockets[0].getsockname()[1]
            started.set()
            self.loop.run_forever()
        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()
        started.wait(5)

    @property
    def url(self) -> str:
        return f"nats://127.0.0.1:{self.port}"

    def stop(self) -> None:
        async def _close() -> None:
            self.server.close()
        asyncio.run_coroutine_threadsafe(_close(), self.loop).result(3)
        self.loop.call_soon_threadsafe(self.loop.stop)

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        info = {"server_id": "FAKE", "server_name": "fake", "version": "2.10.0", "proto": 1, "headers": True,
                "max_payload": 1048576, "jetstream": True, "host": "127.0.0.1", "port": self.port}
        writer.write(f"INFO {json.dumps(info)}\r\n".encode())
        subs: list[tuple[str, str]] = []
        try:
            while True:
                line = (await reader.readline()).decode().rstrip("\r\n")
                if not line:
                    break
                op, *args = line.split(" ")
                if op == "CONNECT":
                    continue
                if op == "PING":
                    writer.write(b"PONG\r\n")
                elif op == "SUB":
                    subs.append((args[0], args[-1]))
                elif op in ("HPUB", "PUB"):
                    subject, reply = args[0], (args[1] if len(args) == (4 if op == "HPUB" else 3) else "")
                    sizes = [int(a) for a in args[-2:]] if op == "HPUB" else [0, int(args[-1])]
                    raw = await reader.readexactly(sizes[1] + 2)
                    block, payload = raw[:-2][:sizes[0]], raw[:-2][sizes[0]:]
                    headers = dict(h.split(": ", 1) for h in block.decode().split("\r\n")[1:] if ": " in h)
                    if reply:
                        ack = self._ack(subject, headers, payload)
                        sid = next((s for pattern, s in subs if reply.startswith(pattern.rstrip("*"))), None)
                        if sid is not None:
                            body = json.dumps(ack).encode()
                            writer.write(f"MSG {reply} {sid} {len(body)}\r\n".encode() + body + b"\r\n")
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    def _ack(self, subject: str, headers: dict[str, str], payload: bytes) -> dict[str, Any]:
        self.publishes += 1
        if self.no_stream or not subject.startswith(self.subjects):
            return {"error": {"code": 503, "err_code": 10039, "description": "no stream matches subject"}}
        msg_id = headers.get("Nats-Msg-Id")
        if msg_id and msg_id in self.seen:
            return {"stream": self.stream, "seq": len(self.messages), "duplicate": True}
        if msg_id:
            self.seen.add(msg_id)
        self.messages.append({"subject": subject, "msg_id": msg_id, "payload": payload})
        return {"stream": self.stream, "seq": len(self.messages)}
