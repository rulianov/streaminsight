"""Cycle 25 (1.4.0): the PES timing table through the service. `/api/analysis/{id}/pes-table` of an own id runs the inherited
monolith method, a legacy id is forwarded, the detail has no blobs, and the child-process analysis (the worker path) gives the
same table and timing issues as the monolith's analyze_file."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from streamscope import pestable
from streamscope.analyzer import analyze_file
from streamscope.worker import run_job

from .pes_synth import AUDIO, VIDEO, Mux, adts_frame, h264_au, h264_sps, pes
from .helpers import store_kinds
from .test_api import ApiBase


def write_pes_ts(path: Path) -> Path:
    """Reordered H.264 video with one PES header fault and AAC audio with a gap: rows and problems in both tables."""
    mux = Mux()
    sps = h264_sps(reorder=2)
    seq, d = [("IDR", 0)], 0
    while len(seq) < 40:
        seq += [("P", d + 3), ("B", d + 1), ("B", d + 2)]
        d += 3
    base = mux.stc90(0.05) + 40500
    for k, (typ, di) in enumerate(seq[:40]):
        kw = {"flags": 1} if k == 9 else {}
        mux.add(VIDEO, 0.05 + k * 0.04, pes(0xE0, h264_au(typ, sps=sps if typ == "IDR" else b""), base + (di + 1) * 3600,
                                            None if typ == "B" else base + k * 3600, **kw))
    shift = 0
    for k in range(60):
        shift += 960 if k == 30 else 0
        mux.add(AUDIO, 0.05 + k * 1920 / 90000, pes(0xC0, adts_frame(), mux.stc90(0.05) + 18000 + k * 1920 + shift, length=None))
    mux.build(path, tail_s=1.0)
    return path


class PesTableApi(ApiBase):
    def setUp(self):
        super().setUp()
        self.pes_ts = write_pes_ts(self.tmp / "captures" / "pes.ts")
        self.result = analyze_file(self.pes_ts)
        self.id = self.store.create(str(self.pes_ts))
        self.finish(self.id, self.result)

    def test_own_id_runs_the_inherited_method(self):
        calls = len(self.stub.calls)
        s, body, h = self.j("GET", f"/api/analysis/{self.id}/pes-table?pid={VIDEO}")
        self.assertEqual((s, body["pid"], body["kind"], h["cache-control"], h["x-served-by"]), (200, VIDEO, "video", "no-store", "ts-analysis"))
        self.assertNotIn("x-si-upstream", h)
        self.assertEqual(len(body["columns"]["packet"]), 40)
        self.assertEqual(body["meta"]["problems"]["PES_HEADER_ERROR"], 1)
        self.assertEqual(body["columns"]["type"][:4], ["IDR", "P", "B", "B"])
        s, body, _ = self.j("GET", f"/api/analysis/{self.id}/pes-table?pid={AUDIO}")
        self.assertEqual((s, body["kind"], body["meta"]["problems"]), (200, "audio", {"AUDIO_PTS_GAP": 1}))
        self.assertEqual(len(self.stub.calls), calls)                      # nothing was forwarded

    def test_errors_are_the_monolith_errors(self):
        self.assertEqual(self.j("GET", f"/api/analysis/{self.id}/pes-table?pid=abc")[:2], (400, {"error": "pid must be an integer"}))
        self.assertEqual(self.j("GET", f"/api/analysis/{self.id}/pes-table")[0], 400)
        self.assertEqual(self.j("GET", f"/api/analysis/{self.id}/pes-table?pid=999")[:2], (404, {"error": pestable.NO_TABLE}))
        self.assertEqual(self.j("GET", f"/api/analysis/{self.id + 7}/pes-table?pid=256")[:2], (404, {"error": "not found"}))
        old = self.store.create(str(self.ts))
        self.finish(old, {"analyzer_version": 5})
        self.assertEqual(self.j("GET", f"/api/analysis/{old}/pes-table?pid=256")[:2], (404, {"error": pestable.NO_TABLE}))

    def test_legacy_id_is_forwarded_with_its_query(self):
        self.stub.routes[("GET", "/api/analysis/29/pes-table")] = (200, {"Cache-Control": "no-store"}, b'{"pid":256,"columns":{}}')
        s, h, b = self.req("GET", "/api/analysis/29/pes-table?pid=256")
        self.assertEqual((s, b, h["x-si-upstream"], h["x-served-by"]), (200, b'{"pid":256,"columns":{}}', "legacy-core", "ts-analysis"))
        self.assertEqual(self.stub.calls[-1][:2], ("GET", "/api/analysis/29/pes-table?pid=256"))
        s, _, b = self.req("GET", "/api/analysis/7/pes-table?pid=256")      # legacy 404 relayed
        self.assertEqual((s, b), (404, b'{"error":"not found"}'))

    def test_without_the_route_branch_the_path_would_be_a_400(self):
        """The generic detail branch does int('pes-table'): this is what the dedicated branch prevents."""
        s, body, _ = self.j("GET", f"/api/analysis/{self.id}/pes-table?pid={VIDEO}")
        self.assertNotEqual(s, 400)

    def test_detail_has_no_blobs_and_keeps_everything_else(self):
        s, body, _ = self.j("GET", f"/api/analysis/{self.id}")
        self.assertEqual(s, 200)
        self.assertNotIn("blob", json.dumps(body))
        self.assertEqual(set(body["result"]["pes_table"]["pids"][str(VIDEO)]["data"]), {"encoding", "raw_bytes"})
        public = pestable.public_result(self.result)
        self.assertEqual(json.dumps(body["result"], sort_keys=True), json.dumps(json.loads(json.dumps(public, default=str)), sort_keys=True))


class WorkerParity(unittest.TestCase):
    def test_child_process_analysis_equals_the_monolith_analysis(self):
        tmp = Path(tempfile.mkdtemp(prefix="ta-pes-")).resolve()
        ts = write_pes_ts(tmp / "pes.ts")
        direct = json.loads(json.dumps(analyze_file(ts), default=str))
        via_child = run_job("analyze", {"path": str(ts)})
        self.assertGreaterEqual(via_child["analyzer_version"], 6)
        self.assertEqual(via_child["timing_issues"], direct["timing_issues"])
        for pid in (VIDEO, AUDIO):
            a, b = pestable.table(via_child, pid), pestable.table(direct, pid)
            self.assertEqual(a, b)
            self.assertEqual(via_child["pes_table"]["pids"][str(pid)]["data"], direct["pes_table"]["pids"][str(pid)]["data"])
        self.assertEqual(via_child["pes_table"]["av"], direct["pes_table"]["av"])


for _kind in store_kinds():
    globals()[f"PesTableApi_{_kind}"] = type(f"PesTableApi_{_kind}", (PesTableApi, unittest.TestCase), {"kind": _kind})
del _kind

if __name__ == "__main__":
    unittest.main()
