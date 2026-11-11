"""Driver events: one JSON line on stdout (the Job log) and the same document on the bench NATS subject `c14.driver.event`, where the collector records the stage windows and the guard
resets its per-stage budgets. A NATS failure never stops a stage: the line on stdout is the fallback and the loss is counted."""
from __future__ import annotations

import asyncio
import json
import threading
from typing import Any

SUBJECT = "c14.driver.event"


class EventPublisher:
    def __init__(self, nats_url: str) -> None:
        self.lost = 0
        self._nc: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._started = bool(nats_url)
        if not nats_url:
            return
        ready = threading.Event()

        def run() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop

            async def connect() -> None:
                try:
                    import nats
                    self._nc = await nats.connect(nats_url, connect_timeout=5, max_reconnect_attempts=-1)
                except Exception:                                  # noqa: BLE001
                    self._nc = None
                ready.set()
            loop.run_until_complete(connect())
            loop.run_forever()

        threading.Thread(target=run, daemon=True).start()
        ready.wait(15)

    def __call__(self, event: dict[str, Any]) -> None:
        line = json.dumps(event, default=str)
        print(line, flush=True)
        if self._nc is None or self._loop is None:
            if self._started:
                self.lost += 1
            return
        try:
            asyncio.run_coroutine_threadsafe(self._nc.publish(SUBJECT, line.encode()), self._loop).result(5)
        except Exception:                                          # noqa: BLE001
            self.lost += 1

    def close(self) -> None:
        if self._nc is not None and self._loop is not None:
            try:
                asyncio.run_coroutine_threadsafe(self._nc.drain(), self._loop).result(10)
            except Exception:                                      # noqa: BLE001
                pass
            self._loop.call_soon_threadsafe(self._loop.stop)
