"""The ThreadingHTTPServer of the API and the writer's health server, with a real listen() backlog (1.1.1) and accept-to-handler timing (1.1.2)."""
from __future__ import annotations

import threading
import time
from http.server import ThreadingHTTPServer
from typing import Any

_tl = threading.local()


def take_accept_delay() -> float:
    """Seconds between the accept thread getting the connection and the handler thread starting to run (thread start + GIL wait); 0 outside a server thread."""
    d, _tl.delay = float(getattr(_tl, "delay", 0.0)), 0.0
    return d


def make_server(addr: tuple[str, int], handler: type, backlog: int = 128) -> ThreadingHTTPServer:
    """socketserver's default `request_queue_size` is 5: with ~40 clients connecting at once while the accept thread waits for the GIL, the kernel drops the
    handshake and the client retransmits after 1, 3 and 7 s, so a request the pod would have answered (or refused with 503) in milliseconds takes 7 s end to
    end. The class attribute is read by server_activate() inside the constructor, hence the subclass.
    1.1.2: the time from accept() to the handler thread running is measured (`accept_delay_s`); time the connection spent in the KERNEL queue before accept()
    cannot be seen from Python, only inferred from the client's total minus the handler's own time (header X-SI-Handler-Ms)."""
    class Server(ThreadingHTTPServer):
        request_queue_size = max(5, int(backlog))

        def process_request(self, request: Any, client_address: Any) -> None:
            accepted = time.monotonic()
            t = threading.Thread(target=self._serve, args=(request, client_address, accepted), daemon=self.daemon_threads)
            t.start()

        def _serve(self, request: Any, client_address: Any, accepted: float) -> None:
            _tl.delay = time.monotonic() - accepted
            self.process_request_thread(request, client_address)
    httpd = Server(addr, handler)
    httpd.daemon_threads = True
    return httpd
