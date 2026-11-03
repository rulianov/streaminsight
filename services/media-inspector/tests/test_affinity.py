"""Frame affinity: owner function (stability, remap rate) and in-service forwarding between real replicas
(two Handler servers on one host; peers are "ip:port" strings here, plain IPs in the cluster)."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from media_inspector.affinity import Affinity, owner_of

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


if __name__ == "__main__":
    unittest.main()
