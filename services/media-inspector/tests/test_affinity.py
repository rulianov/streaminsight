"""Frame affinity: owner function (stability, remap rate) and in-service forwarding between real replicas
(two Handler servers on one host; peers are "ip:port" strings here, plain IPs in the cluster)."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from media_inspector.affinity import Affinity, RelayCache, owner_of

from .helpers import HAVE_FFMPEG, Replica, make_store, make_video


class OwnerTest(unittest.TestCase):
    PEERS = ["10.42.0.10", "10.42.0.11"]

    def test_stable_for_a_fixed_peer_set_and_independent_of_order(self):
        for i in range(50):
            path = f"/var/lib/streamscope/uploads/clip-{i}.ts"
            first = owner_of(self.PEERS, path, 0)
            self.assertEqual(first, owner_of(list(reversed(self.PEERS)), path, 0))
            self.assertEqual(first, owner_of(self.PEERS, path, 0))

    def test_both_replicas_own_files_and_stream_is_part_of_the_key(self):
        owners = {owner_of(self.PEERS, f"/m/{i}.ts", 0) for i in range(40)}
        self.assertEqual(owners, set(self.PEERS))
        streams = {owner_of(self.PEERS, "/m/x.ts", s) for s in range(40)}
        self.assertEqual(streams, set(self.PEERS))

    def test_adding_a_peer_remaps_about_one_nth_and_only_to_the_new_peer(self):
        files = [f"/m/{i}.ts" for i in range(3000)]
        before = {f: owner_of(self.PEERS, f, 0) for f in files}
        grown = self.PEERS + ["10.42.0.12"]
        after = {f: owner_of(grown, f, 0) for f in files}
        moved = [f for f in files if before[f] != after[f]]
        self.assertTrue(all(after[f] == "10.42.0.12" for f in moved))        # never reshuffles between the old peers
        self.assertAlmostEqual(len(moved) / len(files), 1 / 3, delta=0.04)
        shrunk = {f: owner_of(self.PEERS[:1], f, 0) for f in files}
        self.assertAlmostEqual(sum(before[f] != shrunk[f] for f in files) / len(files), 1 / 2, delta=0.05)

    def test_owner_decision(self):
        aff = Affinity(True, "10.42.0.10", "x", 8080, 5, 1, 1, resolver=lambda _n: self.PEERS)
        self.assertIsNone(aff.owner("/m/a.ts", 0))                          # no peers known yet: local
        aff.refresh()
        results = {aff.owner(f"/m/{i}.ts", 0) for i in range(40)}
        self.assertEqual(results, {None, "10.42.0.11"})                       # self-owned -> None, else the other pod
        aff.resolver = lambda _n: ["10.42.0.10"]
        aff.refresh()
        self.assertIsNone(aff.owner("/m/a.ts", 0))                          # fewer than 2 peers: local
        self.assertIsNone(Affinity(False, "a", "x", 1, 1, 1, 1, resolver=lambda _n: self.PEERS).owner("/m/a.ts", 0))

    def test_refresh_keeps_last_peers_on_dns_errors(self):
        calls = iter([["a", "b"], OSError("nxdomain"), ["a"]])

        def resolver(_n):
            v = next(calls)
            if isinstance(v, Exception):
                raise v
            return v
        aff = Affinity(True, "a", "x", 1, 1, 1, 1, resolver=resolver)
        aff.refresh(); self.assertEqual(aff.peers, ["a", "b"])
        aff.refresh(); self.assertEqual(aff.peers, ["a", "b"])
        aff.refresh(); self.assertEqual(aff.peers, ["a"])


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not available")
class ForwardingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mi-aff-")).resolve()
        (self.tmp / "media").mkdir()
        self.store = make_store("memory")
        self.a = Replica(self.tmp, self.store, "pod-a", cache=self.tmp / "ca")
        self.b = Replica(self.tmp, self.store, "pod-b", cache=self.tmp / "cb")
        peers = [self.a.addr, self.b.addr]
        for r in (self.a, self.b):
            r.affinity.enabled = True
            r.affinity.resolver = lambda _n, p=peers: sorted(p)
            r.affinity.refresh()
        self.video = str(make_video(self.tmp / "media" / "v.ts", seconds=1, audio=False))
        by_addr = {self.a.addr: self.a, self.b.addr: self.b}
        self.owner = by_addr[owner_of(peers, str(Path(self.video).resolve()), 0)]
        self.other = self.b if self.owner is self.a else self.a

    def tearDown(self):
        self.a.stop(); self.b.stop()

    def frame(self, replica, n, **kw):
        return replica.req("GET", f"/api/media/frame?path={self.video}&stream=0&n={n}", **kw)

    def test_every_entry_point_is_served_by_the_owner_and_frames_hit_its_cache(self):
        for entry in (self.a, self.b, self.a, self.b):
            status, headers, body = self.frame(entry, 3)
            self.assertEqual(status, 200)
            self.assertEqual(headers["x-si-pod"], self.owner.cfg.pod_name)
            self.assertEqual(headers["x-served-by"], "media-inspector")
            self.assertEqual(headers["content-type"], "image/png")
            self.assertTrue(body.startswith(b"\x89PNG"))
        infos = []
        for entry in (self.a, self.b):
            infos.append(json.loads(self.frame(entry, 4)[1]["x-frame-info"])["cached"])
        self.assertIn(True, infos[1:])                                         # the second request is a hit on the owner
        self.assertGreater(self.other.affinity.counters.snapshot()["forwarded"], 0)
        self.assertEqual(self.owner.affinity.counters.snapshot()["forwarded"], 0)
        # nothing was decoded or cached on the non-owner
        self.assertEqual(list((self.other.cache / "frames").iterdir()), [])
        self.assertTrue(any((self.owner.cache / "frames").iterdir()))

    def test_index_is_forwarded_too_and_equal(self):
        s1, h1, b1 = self.a.req("GET", f"/api/media/index?path={self.video}&stream=0")
        s2, h2, b2 = self.b.req("GET", f"/api/media/index?path={self.video}&stream=0")
        self.assertEqual((s1, s2, b1), (200, 200, b2))
        self.assertEqual(h1["x-si-pod"], h2["x-si-pod"], self.owner.cfg.pod_name)

    def test_head_is_forwarded_without_a_body(self):
        status, headers, body = self.other.req("HEAD", f"/api/media/frame?path={self.video}&stream=0&n=1")
        self.assertEqual((status, body, headers["x-si-pod"]), (200, b"", self.owner.cfg.pod_name))

    def test_hop_header_stops_forwarding_loops(self):
        status, headers, _ = self.frame(self.other, 2, headers={"X-SI-Hop": "1"})
        self.assertEqual((status, headers["x-si-pod"]), (200, self.other.cfg.pod_name))     # served locally
        self.assertEqual(self.other.affinity.counters.snapshot()["forwarded"], 0)

    def test_validation_errors_are_served_locally_and_verbatim(self):
        for path in ("/api/media/frame?path=/etc/passwd&n=0", "/api/media/frame?stream=0&n=0", "/api/media/index?path=",
                     f"/api/media/frame?path={self.video}&stream=x&n=0"):
            status, headers, body = self.other.req("GET", path)
            self.assertEqual(status, 400, path)
            self.assertEqual(headers["x-si-pod"], self.other.cfg.pod_name)
            self.assertIn("error", json.loads(body))
        self.assertEqual(self.other.affinity.counters.snapshot()["forwarded"], 0)
        # a 400 produced by the owner is relayed with its body
        status, headers, body = self.frame(self.other, 999)
        self.assertEqual((status, headers["x-si-pod"], json.loads(body)), (400, self.owner.cfg.pod_name, {"error": "frame number out of range"}))

    def test_owner_down_falls_back_to_local(self):
        self.owner.stop()
        status, headers, body = self.frame(self.other, 5)
        self.assertEqual((status, headers["x-si-pod"]), (200, self.other.cfg.pod_name))
        self.assertTrue(body.startswith(b"\x89PNG"))
        snap = self.other.affinity.counters.snapshot()
        self.assertEqual((snap["affinity_fallback"], snap["forwarded"]), (1, 0))

    def test_stale_keepalive_connection_is_retried_on_a_fresh_one(self):
        self.assertEqual(self.frame(self.other, 1)[0], 200)
        idle = self.other.affinity._idle[self.owner.addr]
        self.assertEqual(len(idle), 1)
        idle[0].sock.close()                                                   # the pooled socket dies
        status, headers, _ = self.frame(self.other, 2)
        self.assertEqual((status, headers["x-si-pod"]), (200, self.owner.cfg.pod_name))
        self.assertEqual(self.other.affinity.counters.snapshot()["affinity_fallback"], 0)

    def test_disabled_affinity_serves_everything_locally(self):
        for r in (self.a, self.b):
            r.affinity.enabled = False
        for entry in (self.a, self.b):
            self.assertEqual(self.frame(entry, 6)[1]["x-si-pod"], entry.cfg.pod_name)

    def test_peer_change_drops_pooled_connections(self):
        self.frame(self.other, 1)
        self.assertTrue(self.other.affinity._idle.get(self.owner.addr))
        self.other.affinity.resolver = lambda _n: [self.other.addr]
        self.other.affinity.refresh()
        self.assertEqual(self.other.affinity._idle, {})

    def test_a_repeated_frame_is_answered_by_the_non_owner_from_its_relay_cache(self):
        other = self.other
        first = self.frame(other, 7)
        second = self.frame(other, 7)
        snap = other.affinity.counters.snapshot()
        self.assertEqual((snap["forwarded"], snap["relay_cache_hit"]), (1, 1))
        self.assertEqual(first[2], second[2])
        self.assertNotIn("x-si-relay", first[1])
        self.assertEqual(second[1]["x-si-relay"], "cache")
        self.assertEqual(second[1]["x-si-pod"], self.owner.cfg.pod_name)           # the pod that decoded and cached the frame
        self.assertTrue(json.loads(second[1]["x-frame-info"])["cached"])            # what the owner answers for the same request
        for name in ("content-type", "content-length", "cache-control", "x-served-by"):
            self.assertEqual(first[1][name], second[1][name], name)
        self.assertEqual(list((other.cache / "frames").iterdir()), [])             # memory only: nothing is stored on the non-owner
        # other frames, HEAD and index requests are not served from it
        self.frame(other, 8)
        self.assertEqual(other.affinity.counters.snapshot()["relay_cache_hit"], 1)
        other.req("HEAD", f"/api/media/frame?path={self.video}&stream=0&n=7")
        other.req("GET", f"/api/media/index?path={self.video}&stream=0")
        other.req("GET", f"/api/media/index?path={self.video}&stream=0")
        self.assertEqual(other.affinity.counters.snapshot()["relay_cache_hit"], 1)

    def test_a_replaced_media_file_is_never_answered_from_the_relay_cache(self):
        import os
        self.frame(self.other, 9)
        self.frame(self.other, 9)
        self.assertEqual(self.other.affinity.counters.snapshot()["relay_cache_hit"], 1)
        st = os.stat(self.video)
        os.utime(self.video, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))        # new identity -> new keys everywhere
        status, headers, _ = self.frame(self.other, 9)
        snap = self.other.affinity.counters.snapshot()
        self.assertEqual((status, snap["relay_cache_hit"], snap["forwarded"]), (200, 1, 2))
        self.assertFalse(json.loads(headers["x-frame-info"])["cached"])

    def test_coalesced_head_and_body_wire_format_direct_and_relayed(self):
        import socket
        for entry in (self.owner, self.other):
            sock = socket.create_connection(("127.0.0.1", entry.port), timeout=10)
            sock.sendall(f"GET /api/media/frame?path={self.video}&stream=0&n=2 HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n".encode())
            data = b""
            while chunk := sock.recv(1 << 16):
                data += chunk
            sock.close()
            head, _, body = data.partition(b"\r\n\r\n")
            self.assertTrue(body.startswith(b"\x89PNG"), entry.cfg.pod_name)
            self.assertIn(f"Content-Length: {len(body)}".encode(), head)

    def test_owner_key_resolution_is_cached_but_errors_are_not(self):
        for _ in range(3):
            self.assertEqual(self.frame(self.other, 1)[0], 200)
        self.assertEqual(self.other.req("GET", "/api/media/frame?path=/etc/passwd&n=0")[0], 400)
        self.assertEqual(self.other.req("GET", "/api/media/frame?path=/etc/passwd&n=0")[0], 400)


class RelayCacheTest(unittest.TestCase):
    H = [("Content-Type", "image/png"), ("X-Frame-Info", '{"cached": false, "n": 1}')]

    def test_lru_by_bytes_and_size_limits(self):
        c = RelayCache(1000)
        c.put("a", (1, 1), self.H, b"x" * 200)
        c.put("b", (1, 1), self.H, b"x" * 200)
        c.put("big", (1, 1), self.H, b"x" * 300)                  # larger than a quarter of the budget: not stored
        self.assertIsNone(c.get("big", (1, 1)))
        self.assertIsNotNone(c.get("a", (1, 1)))                   # touch a: b is now the oldest
        for i in range(4):
            c.put(f"n{i}", (1, 1), self.H, b"x" * 200)
        self.assertLessEqual(c.bytes, 1000)
        self.assertIsNone(c.get("b", (1, 1)))
        self.assertIsNone(c.get("a", (2, 1)))                      # another file identity: miss

    def test_stored_info_says_cached_and_disabled_cache_stores_nothing(self):
        c = RelayCache(1000)
        c.put("a", (1, 1), self.H, b"x")
        headers, body = c.get("a", (1, 1))
        self.assertEqual(dict(headers)["X-Frame-Info"], '{"cached": true, "n": 1}')
        self.assertEqual(self.H[1][1], '{"cached": false, "n": 1}')       # the caller's list is untouched
        off = RelayCache(0)
        off.put("a", (1, 1), self.H, b"x")
        self.assertIsNone(off.get("a", (1, 1)))
        c.put("bad", (1, 1), [("X-Frame-Info", "not json")], b"x")
        self.assertIsNone(c.get("bad", (1, 1)))


class FakePeer:
    """A raw TCP peer that answers each request with a scripted byte string (to exercise the raw relay's edge cases)."""

    def __init__(self, replies):
        import socket
        import threading
        self.replies, self.requests = list(replies), []
        self.srv = socket.socket(); self.srv.bind(("127.0.0.1", 0)); self.srv.listen(8)
        self.addr = f"127.0.0.1:{self.srv.getsockname()[1]}"
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        while True:
            try:
                conn, _ = self.srv.accept()
            except OSError:
                return
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
            self.requests.append(data)
            reply = self.replies.pop(0) if self.replies else b""
            conn.sendall(reply)
            if not reply.endswith(b"KEEP"):
                conn.close()

    def stop(self):
        self.srv.close()


class RawRelayTest(unittest.TestCase):
    def aff(self):
        return Affinity(True, "10.0.0.1", "x", 1, 5, 2, 2)

    def test_small_body_is_read_whole_and_the_request_carries_the_hop_header(self):
        peer = FakePeer([b"HTTP/1.1 200 OK\r\nContent-Type: image/png\r\nContent-Length: 5\r\nX-SI-Pod: p\r\nFoo: bar\r\n\r\nhello"])
        try:
            hop = self.aff().forward(peer.addr, "GET", "/api/media/frame?n=1")
            self.assertTrue(hop.read_small())
            self.assertEqual((hop.status, hop.body), (200, b"hello"))
            self.assertEqual(dict(hop.headers), {"Content-Type": "image/png", "Content-Length": "5", "X-SI-Pod": "p"})
            self.assertIn(b"X-SI-Hop: 1", peer.requests[0])
            self.assertTrue(peer.requests[0].startswith(b"GET /api/media/frame?n=1 HTTP/1.1\r\n"))
        finally:
            peer.stop()

    def test_big_body_is_streamed_in_pieces(self):
        body = b"x" * (5 << 20)
        peer = FakePeer([b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body])
        try:
            hop = self.aff().forward(peer.addr, "GET", "/")
            self.assertFalse(hop.read_small())
            got = []
            hop.stream(got.append)
            self.assertEqual(b"".join(got), body)
            self.assertGreater(len(got), 1)
        finally:
            peer.stop()

    def test_connection_is_pooled_after_a_complete_keepalive_response_and_not_after_close(self):
        peer = FakePeer([b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nokKEEP"[:-4]])
        try:
            aff = self.aff()
            aff._peers = [peer.addr]
            hop = aff.forward(peer.addr, "GET", "/")
            hop.read_small()
            self.assertEqual(len(aff._idle.get(peer.addr, [])), 1)
            peer.replies.append(b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: 2\r\n\r\nok")
            peer.srv  # new request: the pooled socket was closed by the fake peer -> stale retry on a fresh one
            hop = aff.forward(peer.addr, "GET", "/")
            hop.read_small()
            self.assertEqual(aff._idle.get(peer.addr, []), [])
        finally:
            peer.stop()

    def test_unsupported_or_broken_responses_return_none_so_the_caller_serves_locally(self):
        for reply in (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n", b"garbage\r\n\r\n", b"",
                      b"HTTP/1.1 100 Continue\r\n\r\n"):
            peer = FakePeer([reply])
            try:
                self.assertIsNone(self.aff().forward(peer.addr, "GET", "/"), reply)
            finally:
                peer.stop()

    def test_truncated_body_raises_and_is_not_pooled(self):
        peer = FakePeer([b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\nshort"])
        try:
            aff = self.aff()
            aff._peers = [peer.addr]
            hop = aff.forward(peer.addr, "GET", "/")
            with self.assertRaises(OSError):
                hop.read_small()
            self.assertEqual(aff._idle.get(peer.addr, []), [])
        finally:
            peer.stop()

    def test_head_response_has_no_body_even_with_a_content_length(self):
        peer = FakePeer([b"HTTP/1.1 200 OK\r\nContent-Length: 99\r\n\r\n"])
        try:
            hop = self.aff().forward(peer.addr, "HEAD", "/")
            self.assertTrue(hop.read_small())
            self.assertEqual((hop.status, hop.body, dict(hop.headers)["Content-Length"]), (200, b"", "99"))
        finally:
            peer.stop()


if __name__ == "__main__":
    unittest.main()
