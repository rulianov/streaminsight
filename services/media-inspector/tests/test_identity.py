"""Pins the copied code (adapters.proxy_key <- ProxyManager.request) and every reused function to the originals.

Two layers: (1) behaviour: the real ProxyManager.request is run (thread start stubbed) and must derive the same key and
raise the same errors as the copy; (2) source digests: if the baseline originals ever change, the copy and the reuse
assumptions must be reviewed again."""
from __future__ import annotations

import hashlib
import inspect
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

from streamscope import app, media
from streamscope.monitor import MonitorManager

from media_inspector.adapters import proxy_key

A = app.ApiHandler
# sha256 of inspect.getsource(...) in the baseline (BASELINE in prepare-context.sh). A mismatch means the originals changed: re-check copy and reuse.
# Cycle 24 re-review: _serve_file (one open, then _serve_handle), probe (GOP read miss-safe), _decoder_revision (KEY_THREADS),
# ProxyManager.request (free-space check, NoSpace; key derivation unchanged: proxy_key copy still equal), .status (a complete
# in-memory job whose file the cleaner removed is "missing"), ._build (build lease, provenance note, no stray .tmp.mp4).
BASELINE_DIGESTS = {
    # cycle 21 W2: t=/field=/win=/w=, sessions, cache before the decode slot
    "ApiHandler._frame": ("4c127d35029b57dcfd1f18b1459c61b3042b118578f88f2467efc5ee38fa5b52", A._frame),
    "ApiHandler._metrics": ("60cb288109a4d3a49ad2811b4aec577875c133c23b369eafed99566d6bb1f733", A._metrics),
    "ApiHandler._index": ("6841aa01d40e3cd7b9d98c67a11ff5596253c1535d7dd28e0ce596aa22d288d9", A._index),
    # cycle 21 inbox fix: falls back to type(self).inbox.moved_path (Handler.inbox = PqMoved, pq-service /v1/moved)
    "ApiHandler._media": ("587d712f35840e1687e427ceadf5172f66b057a21dcfbc495e52dd7d6c3f24af", A._media),
    "ApiHandler._serve_file": ("d0f7bbdd19296a6c5c0cd789d6b89bbb7ef32d3ae1228d317d93a61969ce68ec", A._serve_file),
    "ApiHandler._send": ("ce62ec10683a5edfe468cc56e4a005a8e58d9c279155976ec0b180a6c9875873", A._send),
    # cycle 23 W3: _send_json_bytes (gzip when asked)
    "ApiHandler._json": ("26779b35d13ce3482d393d63df595c1c90f99de6e320759e75218ea02ef4ce58", A._json),
    "ApiHandler._request_json": ("e1bbfdbb4d6864f414793c999792fe26a508ead785b8a92ec476fc1c4409a762", A._request_json),
    "ApiHandler._query": ("353ab1b1719ac60f7bdede9e2dad75f028a1542c78c8f470ff6b8ddf0dea0dbc", A._query),
    "IndexCache.get": ("29f193341064459b44294477e094d03ef49f5b785c19ed4cbb0a4f159f766d69", app.IndexCache.get),
    # cycle 26: probe_raw (deeper probe for dense MPTS), pid/program on streams
    "media.probe": ("7d4c7f8b03aef3d931535afd3f91efdb58904e814b6b4cf4083ab8d517ab8338", media.probe),
    "media._file_key": ("66ba9bd66b0fb03914bedd9241d0b201b4c81c4b9e81abc8838d4be18a978e15", media._file_key),
    # cycle 21 W2: version parameter (index v7; keys keep KEY_INDEX_VERSION 6)
    "media._index_key": ("8cf70f694052b82a8cfec22bd83bb26ec94b19a0c98b86816d12314abd134aaf", media._index_key),
    "media._decoder_revision": ("7ce89f2ff58a5ed0c8f91d5af886705b443227c85d1259ab18d85442d9466219", media._decoder_revision),
    "media.deint_settings": ("29968706dccfba8b442254c9c833c490b8a502dfd636bca2faee50f9056d1aa8", media.deint_settings),
    # cycle 21 W2: _index_key(..., KEY_INDEX_VERSION); proxy_key copies it
    "ProxyManager.request": ("a150c2091d4d6f71348fa0f7acbad2f16006348a1537a939bd78a7ba2aeb09f9", media.ProxyManager.request),
    "ProxyManager.status": ("1bee20033a84ce341b355b6f4db8d56f3b82679911276d57aa3da32ea2dc2f9b", media.ProxyManager.status),
    "ProxyManager.path_for": ("264dce49df3de6b056e99529b1c719dc50c33cf7a64a716b31efc3f9b708f24e", media.ProxyManager.path_for),
    "ProxyManager._build": ("b81fe09c5f2fdb5d707c99b07b57fd2c9f43b2f029a7e86765ee388bc8ebe37a", media.ProxyManager._build),  # reviewed for cycle 37: the ffmpeg run moved to media.run_progress (stderr drain, stall stop); same job fields and errors
    # cycle 21 W2 + W9: PQ references/outputs/inbox (Files supplies settings["pq_dir"] from MI_PQ_DIR)
    "MonitorManager.resolve_media": ("b9cdafa5bf473e7a8af718a5b47914529b8c51153ef594aff2a01f4b030794e2", MonitorManager.resolve_media),
}


class NoThread:
    """Replaces `threading` inside streamscope.media for ProxyManager.request: no build thread is started."""
    started = []

    class Thread:
        def __init__(self, target=None, args=(), daemon=None):
            NoThread.started.append(args)

        def start(self):
            pass

    Lock = staticmethod(threading.Lock)


class ProxyKeyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mi-id-")).resolve()
        self.f = self.tmp / "a.ts"
        self.f.write_bytes(b"a" * 1000)
        NoThread.started.clear()

    def legacy(self, stream, deint, parity, width):
        with mock.patch.object(media, "threading", NoThread):
            return media.ProxyManager(self.tmp / "cache").request(self.f, stream, deint, parity, width)

    def test_key_matches_legacy_request(self):
        cases = [(0, "off", "auto", 1280), (0, "1", None, 0), (0, "bwdif", "tff", 960), (1, None, "bff", 1280),
                 (0, "True", "", 960), (2, "yadif", "bff", 0), (0, "W3FDIF", "TFF", 1280)]
        for stream, deint, parity, width in cases:
            legacy = self.legacy(stream, deint, parity, width)
            key, d, p = proxy_key(self.f, stream, deint, parity, width)
            self.assertEqual(key, legacy["key"], (stream, deint, parity, width))
            self.assertRegex(key, r"^[0-9a-f]{40}$")
            self.assertEqual(legacy, {"key": key, "status": "running", "progress": 0.0})
            self.assertEqual(NoThread.started[-1][2:5], (stream, d, p))       # _build gets the normalised values

    def test_errors_are_identical(self):
        cases = [(0, "off", "auto", 720), (0, "foo", "auto", 1280), (0, "off", "foo", 1280), (0, "off", "auto", -1)]
        for case in cases:
            with self.assertRaises(ValueError) as legacy:
                self.legacy(*case)
            with self.assertRaises(ValueError) as copy:
                proxy_key(self.f, *case)
            self.assertEqual(str(copy.exception), str(legacy.exception), case)
        with self.assertRaises(ValueError) as e:
            proxy_key(self.f, 0, "off", "auto", 720)
        self.assertEqual(str(e.exception), "Playback width must be 960, 1280 or 0 (original)")

    def test_key_follows_every_input(self):
        base = proxy_key(self.f, 0, "off", "auto", 1280)[0]
        self.assertEqual(base, proxy_key(self.f, 0, "off", "auto", 1280)[0])
        for other in ((1, "off", "auto", 1280), (0, "auto", "auto", 1280), (0, "off", "tff", 1280), (0, "off", "auto", 960)):
            self.assertNotEqual(base, proxy_key(self.f, *other)[0], other)
        self.f.write_bytes(b"changed")
        self.assertNotEqual(base, proxy_key(self.f, 0, "off", "auto", 1280)[0])
        with self.assertRaises(OSError):
            proxy_key(self.tmp / "missing", 0, "off", "auto", 1280)

    def test_complete_proxy_status_is_reused_unbound(self):
        """Proxies.status is ProxyManager.status itself, so a complete doc is the legacy one."""
        from media_inspector.adapters import Proxies
        self.assertIs(Proxies.status, media.ProxyManager.status)
        self.assertIs(Proxies.path_for, media.ProxyManager.path_for)


class PqRootsTest(unittest.TestCase):
    """cycle 21 W2: PQ references/outputs are readable media (video extensions only), exactly as the monolith resolves them."""

    def test_pq_files_resolve_like_the_monolith(self):
        from media_inspector.adapters import Files
        tmp = Path(tempfile.mkdtemp(prefix="mi-pq-")).resolve()
        for name in ("references/m.mov", "outputs/e.mp4", "references/notes.txt"):
            (tmp / "pq" / name).parent.mkdir(parents=True, exist_ok=True)
            (tmp / "pq" / name).write_bytes(b"x")
        files = Files([str(tmp / "captures")], tmp / "cache", tmp / "pq")
        for name in ("references/m.mov", "outputs/e.mp4"):
            self.assertEqual(files.resolve_media(str(tmp / "pq" / name)), tmp / "pq" / name)
        for bad in (tmp / "pq" / "references" / "notes.txt", tmp / "elsewhere.mp4"):
            with self.assertRaisesRegex(ValueError, "path is outside the configured media directories"):
                files.resolve_media(str(bad))
        legacy_default = Files([str(tmp / "captures")], tmp / "cache")          # no MI_PQ_DIR: PQ files stay outside
        with self.assertRaisesRegex(ValueError, "outside"):
            legacy_default.resolve_media(str(tmp / "pq" / "outputs" / "e.mp4"))


class MovedInboxTest(unittest.TestCase):
    """cycle 21 inbox fix: ApiHandler._media (reused unchanged) resolves a stale inbox path through Handler.inbox, which
    asks pq-service GET /v1/moved."""

    def test_stale_inbox_path_resolves_through_pq_service(self):
        import json
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from media_inspector.adapters import Files, PqMoved
        tmp = Path(tempfile.mkdtemp(prefix="mi-moved-")).resolve()
        new = tmp / "pq" / "references" / "m.mov"
        new.parent.mkdir(parents=True)
        new.write_bytes(b"x")
        old = tmp / "pq" / "inbox" / "references" / "m.mov"
        seen = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                seen.append(self.path)
                raw = json.dumps({"path": str(new) if "inbox" in self.path else None}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            handler = types.SimpleNamespace()
            duck = type("H", (), {"manager": Files([], tmp / "cache", tmp / "pq"),
                                  "inbox": PqMoved(f"http://127.0.0.1:{httpd.server_address[1]}")})
            handler = duck()
            self.assertEqual(A._media(handler, str(old)), new)
            self.assertTrue(seen[0].startswith("/v1/moved?path="))
            with self.assertRaisesRegex(ValueError, "outside"):
                A._media(handler, str(tmp / "elsewhere.mov"))
            handler = type("H", (), {"manager": Files([], tmp / "cache", tmp / "pq"), "inbox": PqMoved("http://127.0.0.1:9")})()
            with self.assertRaisesRegex(ValueError, "outside|file does not exist"):
                A._media(handler, str(old))                 # pq-service down: the original error stands
        finally:
            httpd.shutdown()
            httpd.server_close()


class DigestTest(unittest.TestCase):
    def test_originals_are_unchanged_in_the_baseline(self):
        for name, (digest, func) in BASELINE_DIGESTS.items():
            got = hashlib.sha256(inspect.getsource(func).encode()).hexdigest()
            self.assertEqual(got, digest, f"{name} changed in the installed streamscope; review the copy / reuse")

    def test_handler_reuses_not_overrides_the_pinned_helpers(self):
        from media_inspector.api import make_handler
        from media_inspector.adapters import Files, Proxies, ProxyService
        from media_inspector.affinity import Affinity
        from media_inspector.config import Config
        cfg = Config.from_env({})
        files, proxies = Files([], "/tmp/x"), Proxies("/tmp/x", None)
        handler = make_handler(files, proxies, ProxyService(proxies, None), None, cfg,
                               Affinity(False, "", "", 8080, 5, 1, 1))
        for name in ("_frame", "_metrics", "_index", "_media", "_serve_file", "_json", "_query"):
            self.assertIs(getattr(handler, name), getattr(app.ApiHandler, name), name)


if __name__ == "__main__":
    unittest.main()
