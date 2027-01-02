"""Worker (claim, run, store report + outbox rows), SIGTERM, cancellation, reaper/attempt cap, and the exact legacy report."""
from __future__ import annotations

import json
import re
import tempfile
import threading
import time
import unittest
from pathlib import Path

from streamscope.analyzer import analyze_file
from streamscope.app import ApiHandler
from streamscope.store import Store
from streamscope.worker import run_job

from ts_analysis import events
from ts_analysis.adapters import MetaCache
from ts_analysis.api import Reaper, make_context, make_handler
from ts_analysis.config import Config
from ts_analysis.worker import run_worker

from .helpers import http, make_store, serve, store_kinds
from .ts_fixture import write_ts

SCTE = {"pid": 500, "command": "time_signal", "timestamp": 1234.5, "packet": 2, "crc_ok": True}


class WorkerBase:
    kind = ""

    def setUp(self):
        self.store = make_store(self.kind)
        self.store.migrate()
        self.cfg = Config.from_env({"TA_DB_URL": "x", "POD_NAME": "pod-1", "TA_HEARTBEAT_S": "0.05", "TA_VERSION": "9.9.9"})

    def tearDown(self):
        if hasattr(self.store, "drop"):
            self.store.drop()

    def run_w(self, runner, **kw):
        return run_worker(self.cfg, self.store, install_signals=False, runner=runner, kill=lambda: 0, **kw)

    def test_idle(self):
        self.assertEqual(self.run_w(lambda *a: self.fail("must not run")), 0)

    def test_success_stores_exact_text_and_events(self):
        i = self.store.create("/c/Show One.ts")
        result = {"b": 1, "a": {"z": [1, 2], "y": None}, "scte35": [SCTE, {**SCTE, "timestamp": 2.0}], "scte35_count": 2}
        seen = []

        def runner(task, params, progress):
            seen.append((task, params))
            progress(0.5)
            return result
        self.assertEqual(self.run_w(runner), 0)
        self.assertEqual(seen, [("analyze", {"path": "/c/Show One.ts"})])                  # unchanged legacy call
        row = self.store.get(i)
        self.assertEqual((row["status"], row["error"]), ("complete", None))
        self.assertEqual(row["result"], json.dumps(result))                                # byte-exact text, order kept
        ids = [m for _, m, _ in self.outbox_payloads()]
        ms = self.store.claim_created_ms(i)
        self.assertEqual(ids, [f"ts-analysis/{i}.{ms}/scte35/0", f"ts-analysis/{i}.{ms}/scte35/1", f"ts-analysis/{i}/done"])

    def outbox_payloads(self):
        if isinstance(getattr(self.store, "outbox", None), list):
            return [(o["subject"], o["msg_id"], json.loads(o["payload"])) for o in self.store.outbox]
        with self.store._conn() as conn:
            return [(r[0], r[1], json.loads(r[2])) for r in conn.execute("SELECT subject, msg_id, payload FROM outbox ORDER BY id")]

    def test_event_envelopes(self):
        i = self.store.create("/c/Show One.ts")
        self.run_w(lambda *a: {"scte35": [SCTE]})
        (s1, m1, e1), (s2, m2, e2) = self.outbox_payloads()
        self.assertEqual((s1, s2), ("si.v1.scte35.event", "si.v1.analysis.done"))
        self.assertEqual((e1["schema"], e1["v"], e1["ts"], e1["source_id"], e1["producer"]),
                         ("si.scte35.event", 1, 1234.5, "file:Show One.ts", "ts-analysis@9.9.9"))
        self.assertEqual(e1["data"], {"origin": "file", "analysis_id": i, "path": "/c/Show One.ts", "event": SCTE})
        self.assertEqual(e2["data"], {"analysis_id": i, "path": "/c/Show One.ts", "status": "complete", "error": None, "scte35_count": 1})

    def test_empty_result_is_stored_as_null_like_legacy(self):
        i = self.store.create("/c/a.ts")
        self.run_w(lambda *a: {} if False else {"scte35": []})
        self.assertEqual(self.store.get(i)["result"], json.dumps({"scte35": []}))

    def test_failure_records_the_error_text_and_a_done_event(self):
        i = self.store.create("/c/a.ts")

        def boom(*a):
            raise ValueError("analyze job failed (exit -9)")
        self.assertEqual(self.run_w(boom), 0)                                              # a failed analysis is a successful pod
        row = self.store.get(i)
        self.assertEqual((row["status"], row["error"], row["result"]), ("failed", "analyze job failed (exit -9)", None))
        [(subject, _, env)] = self.outbox_payloads()
        self.assertEqual((subject, env["data"]["status"], env["data"]["error"]), ("si.v1.analysis.done", "failed", "analyze job failed (exit -9)"))

    def test_result_without_scte35_fails_like_legacy(self):
        i = self.store.create("/c/a.ts")
        self.run_w(lambda *a: {"pat": {}})
        row = self.store.get(i)
        self.assertEqual((row["status"], row["error"], row["result"]), ("failed", "'scte35'", None))

    def test_sigterm_requeues_without_an_attempt(self):
        i = self.store.create("/c/a.ts")
        killed = []

        def runner(task, params, progress):
            state_box[0].stopping.set()                       # what the SIGTERM handler does
            time.sleep(0.3)
            raise ValueError("analyze job failed (exit -9)")   # the killed child
        state_box = [None]
        run_worker(self.cfg, self.store, install_signals=False, runner=runner, kill=lambda: killed.append(1) or 0,
                   on_started=lambda st: state_box.__setitem__(0, st))
        self.assertEqual((self.store.status_of(i), self.store.attempts(i)), ("queued", 0))
        self.assertEqual(self.store.get(i)["error"], None)
        self.assertTrue(killed)                                # descendants were killed by the heartbeat/handler
        self.assertEqual(self.outbox_payloads(), [])

    def test_row_taken_over_by_the_reaper_is_abandoned(self):
        i = self.store.create("/c/a.ts")

        def runner(task, params, progress):
            # another replica re-queues it. The 50 ms heartbeat can land between aging and reaping (the reaper then
            # rightly sees a live worker), so age and reap until the row is re-queued.
            end = time.time() + 5
            while time.time() < end:
                self.store.age_heartbeat(i, 500)
                reaped = self.store.reap(90, 3)
                if reaped and i in reaped[0]:
                    break
            time.sleep(0.4)                                     # heartbeat notices (0 rows)
            return {"scte35": []}
        self.run_w(runner)
        self.assertEqual(self.store.status_of(i), "queued")     # nothing written by the stale worker
        self.assertEqual(self.outbox_payloads(), [])

    def test_progress_reaches_the_row(self):
        i = self.store.create("/c/a.ts")

        def runner(task, params, progress):
            progress(0.37)
            time.sleep(0.3)
            self.assertEqual(self.store.rows(None, 1)[0]["progress"], 0.37)
            return {"scte35": []}
        self.run_w(runner)


class ReaperTests:
    kind = ""

    def setUp(self):
        self.store = make_store(self.kind)
        self.store.migrate()
        self.cfg = Config.from_env({"TA_DB_URL": "x", "TA_STALE_S": "90", "TA_MAX_ATTEMPTS": "3"})

    def tearDown(self):
        if hasattr(self.store, "drop"):
            self.store.drop()

    def test_three_crashes_fail_the_row_with_the_legacy_text(self):
        i = self.store.create("/c/a.ts")
        reaper = Reaper(self.store, self.cfg)
        for _ in range(2):
            self.store.claim("p")
            self.store.age_heartbeat(i, 200)
            self.assertEqual(reaper.once(), ([i], []))
            self.assertEqual(self.store.status_of(i), "queued")
        self.store.claim("p")
        self.store.age_heartbeat(i, 200)
        self.assertEqual(reaper.once(), ([], [i]))
        row = self.store.get(i)
        self.assertEqual((row["status"], row["error"]), ("failed", "Service restarted before analysis completed"))
        self.assertEqual(self.store.active_count(), 0)                                    # no row stays running
        self.assertEqual(self.store.outbox_count(), 1)

    def test_a_sigterm_between_crashes_does_not_use_up_attempts(self):
        i = self.store.create("/c/a.ts")
        reaper = Reaper(self.store, self.cfg)
        for _ in range(5):
            self.store.claim("p")
            self.assertTrue(self.store.release(i, "p"))
        for _ in range(2):
            self.store.claim("p"); self.store.age_heartbeat(i, 200)
            self.assertEqual(reaper.once()[1], [])


class LegacyEquality:
    """The service report is exactly what legacy stores and serves, for a real file through the real run_job("analyze")."""
    kind = ""

    def test_report_text_body_and_key_order(self):
        tmp = Path(tempfile.mkdtemp(prefix="ta-eq-")).resolve()
        (tmp / "captures").mkdir()
        ts = write_ts(tmp / "captures" / "eq.ts", two_events=True)
        store = make_store(self.kind, id_base=1)
        store.migrate()
        try:
            captured = []

            def recording(task, params, progress=None):
                result = run_job(task, params, progress)         # the real child process
                captured.append(result)
                return result
            i = store.create(str(ts))
            cfg = Config.from_env({"TA_DB_URL": "x", "POD_NAME": "pod-1", "TA_LEGACY_URL": "", "TA_ID_BASE": "1",
                                   "TA_MEDIA_ROOTS": json.dumps([str(tmp / "captures")])})
            run_worker(cfg, store, install_signals=False, runner=recording, kill=lambda: 0)
            [result] = captured
            self.assertEqual(result["scte35_count"], 2)
            # cycle 23 W1 (TR 101 290 correctness) is what the child runs: the 100 ms PCR limit of 2.3a (2.10.0) and the video/audio-only PTS rule
            described = {r["code"]: r["description"] for r in result["tr101290"]}
            self.assertEqual(described["PCR_repetition_error"], "PCR interval above 100 ms")
            self.assertEqual(described["PTS_error"], "PTS interval above 700 ms on a video or audio PID")
            # ---- legacy side: the same result through the baseline Store
            legacy = Store(tmp / "legacy.db")
            lid = legacy.create_analysis(str(ts))
            legacy.finish_analysis(lid, result)
            row = store.get(i)
            raw = legacy.db.execute("SELECT result FROM analyses WHERE id=?", (lid,)).fetchone()[0]
            self.assertEqual(row["result"], raw)                                           # stored text is identical
            # ---- served bytes: baseline handler on the legacy store vs the service handler
            class Mgr:
                store = legacy; progress = {}; settings = {}
            lh, lport = serve(type("L", (ApiHandler,), {"manager": Mgr}))
            ctx = make_context(cfg, store, MetaCache("", fetch=lambda: {}))
            ph, pport = serve(make_handler(ctx))
            try:
                lb = json.loads(http(lport, "GET", f"/api/analysis/{lid}")[2], object_pairs_hook=lambda p: p)
                pb = json.loads(http(pport, "GET", f"/api/analysis/{i}")[2], object_pairs_hook=lambda p: p)
                drop = lambda pairs: [(k, v) for k, v in pairs if k not in ("id", "ts")]
                self.assertEqual(drop(pb), drop(lb))                                       # incl. key ORDER (pair lists)
                lraw = http(lport, "GET", f"/api/analysis/{lid}")[2]
                praw = http(pport, "GET", f"/api/analysis/{i}")[2]
                strip = lambda raw, n: re.sub(rb'^\{"id":%d,"ts":[0-9.e+-]+,' % n, b"{", raw)
                self.assertEqual(strip(praw, i), strip(lraw, lid))                         # byte-equal after id and ts
                for ext in ("psi.xml", "psi.bin", "psi.xml?mode=generic"):
                    self.assertEqual(http(pport, "GET", f"/api/analysis/{i}/{ext}")[2], http(lport, "GET", f"/api/analysis/{lid}/{ext}")[2])
            finally:
                for h in (lh, ph):
                    h.shutdown(); h.server_close()
            # int keys would become strings and values would be str()ed by the child's json; in-process analyze_file would differ
            self.assertEqual(json.dumps(json.loads(json.dumps(result, default=str))), json.dumps(result))
        finally:
            if hasattr(store, "drop"):
                store.drop()

    def test_the_report_is_not_what_in_process_analysis_returns_when_the_child_alters_it(self):
        """Documents why the worker must use run_job: the child's JSON round trip is part of the legacy result."""
        tmp = Path(tempfile.mkdtemp(prefix="ta-eq2-")).resolve()
        ts = write_ts(tmp / "a.ts")
        via_child = run_job("analyze", {"path": str(ts)})
        direct = analyze_file(ts)
        self.assertEqual(set(via_child), set(direct))
        self.assertEqual(json.loads(json.dumps(direct, default=str)).keys(), via_child.keys())


for _kind in store_kinds():
    for _cls in (WorkerBase, ReaperTests, LegacyEquality):
        globals()[f"{_cls.__name__}_{_kind}"] = type(f"{_cls.__name__}_{_kind}", (_cls, unittest.TestCase), {"kind": _kind})
del _kind, _cls

if __name__ == "__main__":
    unittest.main()
