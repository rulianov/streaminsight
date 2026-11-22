"""media-inspector API: the /api/media/{info,index,frame,metrics,proxy} and /media/proxy routes of the monolith (app.py),
same shapes, status codes and error texts. The handler subclasses the monolith's ApiHandler and reuses its helpers
and its _frame/_metrics/_index/_media/_serve_file unchanged."""
from __future__ import annotations

import json
import os
import signal
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import psycopg
from streamscope import media
from streamscope.app import ApiHandler, IndexCache

from . import __version__
from . import cache as cachemod
from .adapters import Files, PqMoved, ProxyService, Proxies, decoder_revision
from .affinity import HOP_HEADER, SMALL_BODY, Affinity, RelayCache, log_counters
from .config import Config
from .log import log

SERVED_BY = "media-inspector"
CACHE_SUBDIRS = ("index", "hdr", "proxy", "frames")      # legacy layout under MI_CACHE_DIR
RESOLVE_TTL_S = 5.0
FORWARDED = ("/api/media/frame", "/api/media/index")


class FastHeaders:
    """The subset of email.message.Message the handlers use (`get`, `[]`, `in`, `get_all`), for the hot GET/HEAD requests."""
    __slots__ = ("_h",)

    def __init__(self, items: dict[str, str]) -> None:
        self._h = items

    def get(self, name: str, failobj: Any = None) -> Any:
        return self._h.get(name.lower(), failobj)

    def __getitem__(self, name: str) -> str | None:
        return self._h.get(name.lower())

    def __contains__(self, name: str) -> bool:
        return name.lower() in self._h

    def get_all(self, name: str, failobj: Any = None) -> Any:
        value = self._h.get(name.lower())
        return failobj if value is None else [value]

    def keys(self) -> list[str]:
        return list(self._h)

    def items(self) -> list[tuple[str, str]]:
        return list(self._h.items())


def make_handler(files: Files, proxies: Proxies, pservice: ProxyService, store: Any, cfg: Config,
                 affinity: Affinity, state: dict[str, Any] | None = None, owner: Any = None) -> type[ApiHandler]:
    state = state if state is not None else {"active": 0, "lock": threading.Lock()}
    resolved: dict[str | None, tuple[float, str]] = {}

    class Handler(ApiHandler):
        manager = files
        inbox = PqMoved(cfg.pq_url) if cfg.pq_url else None     # ApiHandler._media's moved-file fallback (cycle 21 fix)
        proxies = None            # set below (the class attribute name is the monolith's)
        indexes = IndexCache()    # per process, LRU 16, as legacy
        server_version = "media-inspector"
        disable_nagle_algorithm = True    # head and body leave in one write; never wait for a delayed ACK on a small tail

        def parse_request(self) -> bool:
            # Cycle 4 fix: http.server parses every header block with the `email` package (~0.4 ms per request on the
            # cluster CPUs, twice per relayed request). Plain `GET|HEAD /api/media/... HTTP/1.1` requests with an ordinary
            # header block take a direct parse; everything else (other methods or paths, HTTP/1.0, Expect, folded or
            # malformed headers, split packets) goes to the stdlib parser untouched, so error texts stay the legacy ones.
            line = self.raw_requestline
            if not (line.startswith((b"GET /api/media/", b"HEAD /api/media/")) and line.endswith(b" HTTP/1.1\r\n")):
                return super().parse_request()
            buf = self.rfile.peek(65536)
            if buf.startswith(b"\r\n"):
                block, size = b"", 2
            else:
                end = buf.find(b"\r\n\r\n")
                if end < 0:
                    return super().parse_request()
                block, size = buf[:end + 2], end + 4
            words = line.decode("iso-8859-1").split()
            if len(words) != 3 or words[1].startswith("//") or b"\r\n " in block or b"\r\n\t" in block \
                    or block.startswith((b" ", b"\t")) or block.lower().count(b"\r\n") > 64 or b"\nexpect:" in b"\n" + block.lower():
                return super().parse_request()
            headers: dict[str, str] = {}
            for raw in block.decode("iso-8859-1").split("\r\n")[:-1] if block else ():
                name, sep, value = raw.partition(":")
                if not sep or not name or name != name.strip() or " " in name:
                    return super().parse_request()
                headers.setdefault(name.lower(), value.strip())
            self.rfile.read(size)
            self.requestline = line.decode("iso-8859-1").rstrip("\r\n")
            self.command, self.path, self.request_version = words[0], words[1], "HTTP/1.1"
            self.headers = FastHeaders(headers)
            self.close_connection = headers.get("connection", "").lower() == "close"
            return True

        def flush_headers(self) -> None:
            # Cycle 4 fix: a response whose body is already in memory goes out with its head in ONE write/segment
            # (the stdlib writes the head and then the body: two syscalls, two segments, one more wake-up per hop).
            body = self.__dict__.pop("_coalesce", None)
            if body is None or not hasattr(self, "_headers_buffer"):
                return super().flush_headers()
            data = b"".join(self._headers_buffer) + body
            self._headers_buffer = []
            self.wfile.write(data)

        def log_message(self, fmt: str, *args: object) -> None:   # structured request log in _guard
            pass

        def send_response(self, code: int, message: str | None = None) -> None:
            self._status = code
            self._sent: set[str] = set()
            super().send_response(code, message)

        def send_header(self, keyword: str, value: str) -> None:
            self._sent.add(keyword.lower())
            super().send_header(keyword, value)

        def end_headers(self) -> None:
            # `Expect: 100-continue` (curl sends it for bodies > 1 MiB) makes http.server call end_headers() without
            # send_response(), so _sent may not exist yet (cycle 4 tester finding: the connection was dropped).
            sent = self.__dict__.setdefault("_sent", set())
            if "x-served-by" not in sent:
                self.send_header("X-Served-By", SERVED_BY)
            if "x-si-pod" not in sent:
                self.send_header("X-SI-Pod", cfg.pod_name)
            super().end_headers()

        def _send(self, body: bytes, content_type: str, status: int = 200, headers: dict[str, str] | None = None) -> None:
            info = (headers or {}).get("X-Frame-Info")
            if info:
                try:
                    affinity.counters.add("frame_local_hit" if json.loads(info).get("cached") else "frame_local_miss")
                except (ValueError, AttributeError):
                    pass
            # Same bytes as ApiHandler._send (pinned by test_identity), but small bodies leave with the head in one write.
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            for name, value in (headers or {"Cache-Control": "no-store"}).items():
                self.send_header(name, value)
            if self.command != "HEAD" and len(body) <= SMALL_BODY:
                self._coalesce = body
                self.end_headers()
                self.__dict__.pop("_coalesce", None)
            else:
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

        def _request_json(self) -> dict:
            if int(self.headers.get("Content-Length", "0")) > 1 << 20:
                self.close_connection = True          # the body is not read; do not reuse the connection
            return ApiHandler._request_json(self)

        def _guard(self, fn: Any, extra: tuple[type[BaseException], ...] = ()) -> None:
            started, self._status = time.time(), 0
            with state["lock"]:
                state["active"] += 1
            try:
                fn()
            except (KeyError, TypeError, ValueError, OSError, AttributeError, json.JSONDecodeError, *extra) as exc:
                self._json({"error": str(exc)}, 400)
            except psycopg.Error as exc:
                log("db.error", level="error", error=str(exc).strip()[:300])
                self._json({"error": "database unavailable"}, 503)
            finally:
                with state["lock"]:
                    state["active"] -= 1
            path = self.path.split("?", 1)[0]
            if path not in ("/healthz", "/readyz"):
                log("http", method=self.command, path=path, status=self._status,
                    ms=round((time.time() - started) * 1000, 1))

        # ---- affinity
        def _file_sig(self, value: str | None) -> tuple[int, int] | None:
            """(size, mtime_ns) of the media file, the identity the owner's frame cache is keyed by; None if unreadable."""
            try:
                st = os.stat(self._owner_key(value))
            except (OSError, ValueError):
                return None
            return st.st_size, st.st_mtime_ns

        def _owner_key(self, value: str | None) -> str:
            """Resolved path used as the hash key. Successful resolutions are remembered for a few seconds (the realpath
            walk is a measurable part of the hop); a wrong or stale key can only pick another owner, never a wrong answer,
            because the owner validates the path itself. Errors are not cached and are raised for the normal path."""
            now = time.monotonic()
            hit = resolved.get(value)
            if hit and now - hit[0] < RESOLVE_TTL_S:
                return hit[1]
            key = str(self._media(value))
            if len(resolved) >= 512:
                resolved.clear()
            resolved[value] = (now, key)
            return key

        def _hop(self, query: dict[str, str]) -> bool:
            """Forward this frame/index request to its owner replica. True = answered (relayed)."""
            if not affinity.enabled or self.headers.get(HOP_HEADER):
                return False
            try:
                owner = affinity.owner(self._owner_key(query.get("path")), int(query.get("stream") or 0))
            except Exception:                          # validation errors come from the normal path, verbatim
                return False
            if owner is None:
                return False
            cacheable = self.command == "GET" and self.path.startswith("/api/media/frame?")
            sig = self._file_sig(query.get("path")) if cacheable else None
            if sig is not None:
                hit = affinity.relay.get(self.path, sig)
                if hit is not None:
                    affinity.counters.add("relay_cache_hit")
                    self.send_response(200)
                    for name, value in hit[0]:
                        self.send_header(name, value)
                    self._coalesce = hit[1]
                    self.end_headers()
                    self.__dict__.pop("_coalesce", None)
                    return True
            hop = affinity.forward(owner, self.command, self.path)
            if hop is None:
                affinity.counters.add("affinity_fallback")
                return False
            try:
                small = hop.read_small()               # nothing has been sent to the client yet: a failure here falls back
            except OSError:
                affinity.counters.add("affinity_fallback")
                return False
            affinity.counters.add("forwarded")
            if sig is not None and small and hop.status == 200:
                affinity.relay.put(self.path, sig, hop.headers, hop.body or b"")
            self.send_response(hop.status)
            for name, value in hop.headers:
                self.send_header(name, value)
            try:
                if small:
                    self._coalesce = None if self.command == "HEAD" else hop.body
                    self.end_headers()
                    self.__dict__.pop("_coalesce", None)
                else:
                    self.end_headers()
                    hop.stream((lambda _b: None) if self.command == "HEAD" else self.wfile.write)
            except (OSError, ValueError):
                self.close_connection = True           # truncated body: the client sees a short read, not a reused stream
            return True

        # ---- routes
        def do_GET(self) -> None:
            self._guard(self._get, (StopIteration,))

        do_HEAD = do_GET

        def _get(self) -> None:
            path, query = self._query()
            if path == "/healthz":
                self._json({"status": "ok"})
            elif path == "/readyz":
                self._ready()
            elif path == "/internal/status":
                self._json(status_doc(cfg, affinity))
            elif path == "/api/media/info":
                self._json(media.probe(self._media(query.get("path")), self.manager.cache_dir))
            elif path == "/api/media/index":
                if self._hop(query):
                    return
                index = self._index(self._media(query.get("path")), query.get("stream"))
                self._json({k: v for k, v in index.items() if k != "seek"})
            elif path == "/api/media/frame":
                if self._hop(query):
                    return
                self._frame(query)
            elif path == "/api/media/metrics":
                self._metrics(query)
            elif path.startswith("/api/media/proxy/"):
                self._json(self.proxies.status(path.rsplit("/", 1)[-1]))
            elif path.startswith("/media/proxy/") and path.endswith(".mp4"):
                key = path.rsplit("/", 1)[-1][:-4]
                if self.proxies.open is None:     # baseline before cycle 24
                    self._serve_file(self.proxies.path_for(key), "video/mp4")
                    return
                handle = self.proxies.open(key)   # playback lease + one open (cycle 24)
                if handle is None:
                    self._json({"error": "playback proxy not found; request it again", "missing": True}, 404)
                else:
                    self._serve_handle(handle, "proxy.mp4", "video/mp4")
            elif path.startswith("/v1/cache/"):
                self._cache("GET", path)
            else:
                self.send_error(404)       # the monolith falls through to its static handler: plain 404

        def _cache(self, method: str, path: str) -> None:
            body = self._request_json() if method in ("POST", "PUT") else None
            status, out = cachemod.handle(owner, method, path, body)
            self._json(out, status)

        def do_PUT(self) -> None:
            self._guard(lambda: self._cache("PUT", self._query()[0]) if self._query()[0].startswith("/v1/cache/")
                        else self._json({"error": "not found"}, 404))

        def _ready(self) -> None:
            try:
                cache = Path(cfg.cache_dir)
                for directory in (cache, cache / "frames"):
                    if not os.access(directory, os.W_OK):
                        raise OSError(f"{directory} is not writable")
                for root in cfg.media_roots:
                    if not os.access(root, os.R_OK | os.X_OK):
                        raise OSError(f"media root {root} is not readable")
            except OSError as exc:
                self._json({"status": "unavailable", "error": str(exc).strip()[:200]}, 503)
            else:
                self._json({"status": "ready"})

        def do_POST(self) -> None:
            self._guard(self._post)

        def _post(self) -> None:
            path, _ = self._query()
            if path == "/api/media/proxy":
                data = self._request_json()
                source = self._media(data.get("path"))
                deint = data.get("deint", data.get("deinterlace"))
                try:
                    proxy = pservice.request(source, int(data.get("stream", 0)), deint, data.get("parity"),
                                             int(data.get("width", 1280)))
                except ValueError as exc:
                    if type(exc).__name__ != "NoSpace":
                        raise
                    self._json({"error": str(exc), "no_space": True}, 503)   # cycle 24 emergency floor
                    return
                self._json(proxy, 202)
            elif path.startswith("/v1/cache/"):
                self._cache("POST", path)
            else:
                self._json({"error": "not found"}, 404)

    Handler.proxies = proxies
    return Handler


def status_doc(cfg: Config, affinity: Affinity) -> dict[str, Any]:
    """GET /internal/status (not routed by the gateway; the tester calls the pod IPs)."""
    return {"service": SERVED_BY, "version": __version__, "pod": cfg.pod_name, "pod_ip": cfg.pod_ip,
            "decoder_revision": decoder_revision(), "affinity": {"enabled": affinity.enabled, "peers": affinity.peers,
                                                                  **affinity.counters.snapshot()},
            "frame_cache_bytes": media.FRAME_CACHE_BYTES, "decode_concurrency": media.DECODE_CONCURRENCY}


class Reaper(threading.Thread):
    """Re-queue (or fail) running proxies whose worker stopped heartbeating. Idempotent: every replica runs it."""

    def __init__(self, store: Any, cfg: Config) -> None:
        super().__init__(name="reaper", daemon=True)
        self.store, self.cfg = store, cfg
        self.halt = threading.Event()

    def once(self) -> tuple[list[str], list[str]]:
        requeued, failed = self.store.reap(self.cfg.stale_s, self.cfg.max_attempts)
        for key in requeued:
            log("proxy.requeued", level="warning", key=key, reason="worker heartbeat stale")
        for key in failed:
            log("proxy.failed", level="error", key=key, reason="worker stopped unexpectedly, attempts used up")
        return requeued, failed

    def run(self) -> None:
        while not self.halt.wait(self.cfg.reap_interval_s):
            try:
                self.once()
            except Exception as exc:
                log("reaper.error", level="error", error=str(exc).strip()[:300])


def build(cfg: Config, store: Any) -> tuple[Files, Proxies, ProxyService, Affinity]:
    files = Files(cfg.media_roots, cfg.cache_dir, cfg.pq_dir)
    proxies = Proxies(cfg.cache_dir, store)
    aff = Affinity(cfg.affinity, cfg.pod_ip, cfg.peers_dns, cfg.http_port, cfg.peers_refresh_s, cfg.hop_connect_s,
                   cfg.hop_timeout_s)
    aff.relay = RelayCache(cfg.relay_cache_bytes)
    return files, proxies, ProxyService(proxies, store), aff


def serve(cfg: Config, store: Any) -> int:
    if os.environ.get("MI_AUTO_MIGRATE") == "1":
        log("migrate.done", schema_version=store.migrate())
    for sub in CACHE_SUBDIRS:
        try:
            (cfg.cache_path / sub).mkdir(parents=True, exist_ok=True)
        except OSError as exc:                # /readyz reports an unwritable cache; the pod stays out of rotation
            log("cache.mkdir", level="error", error=str(exc))
    files, proxies, pservice, affinity = build(cfg, store)
    state: dict[str, Any] = {"active": 0, "lock": threading.Lock()}
    owner = cachemod.start_owner(cfg)       # cycle 24: catalog, leader cleaner, per-pod frames cleaner
    httpd = ThreadingHTTPServer(("0.0.0.0", cfg.http_port),
                                make_handler(files, proxies, pservice, store, cfg, affinity, state, owner))
    httpd.daemon_threads = True
    reaper = Reaper(store, cfg)
    reaper.start()
    affinity.start()
    threading.Thread(target=log_counters, args=(affinity, affinity.halt), daemon=True).start()

    def stop(_signum: int, _frame: Any) -> None:
        log("api.stopping", active=state["active"])
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log("decoder.revision", **decoder_revision())
    log("api.listening", port=cfg.http_port, media_roots=list(cfg.media_roots), cache_dir=cfg.cache_dir,
        affinity=cfg.affinity, pod=cfg.pod_name, version=__version__)
    httpd.serve_forever()
    deadline = time.time() + cfg.drain_s            # let running decodes finish (terminationGracePeriodSeconds covers it)
    while state["active"] > 0 and time.time() < deadline:
        time.sleep(0.2)
    reaper.halt.set()
    affinity.halt.set()
    if owner is not None:
        owner.stop()
    return 0
