"""The ThreadingHTTPServer of the API and the ingest's health server, with a real listen() backlog (1.1.1)."""
from __future__ import annotations

from http.server import ThreadingHTTPServer


def make_server(addr: tuple[str, int], handler: type, backlog: int = 128) -> ThreadingHTTPServer:
    """socketserver's default `request_queue_size` is 5: with ~40 clients connecting at once while the accept thread waits for the GIL, the kernel drops the
    handshake and the client retransmits after 1, 3 and 7 s, so a request the pod would have answered (or refused with 503) in milliseconds takes 7 s end to
    end. The class attribute is read by server_activate() inside the constructor, hence the subclass."""
    class Server(ThreadingHTTPServer):
        request_queue_size = max(5, int(backlog))
    httpd = Server(addr, handler)
    httpd.daemon_threads = True
    return httpd
