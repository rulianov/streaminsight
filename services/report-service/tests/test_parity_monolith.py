"""GOLDEN PARITY (cycle 22 W5): the same synthetic history gives the same report numbers from report-service as from the monolith.

One history (tests/cycle22/synth.py: 1.5 days x 4 inputs, outages incl. a common-cause incident, flapping, SRT reconnects with
INPUT_RECONNECT alarms, a monitor gap, CC/TEI errors, SRT minutes, SCTE-35 events, host samples, SERVICE_START/STOP) is written to a
monolith SQLite database and, through each owner's real code, into the cluster stores:

* monolith: `streamscope.reporting` Rollup (live + backfill) and `ReportService.report()` on the SQLite database;
* cluster: metrics-service (samples through its real ingest applier, `ReportRollup`, its HTTP API), alarm-service and scte35-service
  (their stores and HTTP APIs, `/v1/*/counts`), health-service (its store's `coverage` behind a stub route), stubs for source-registry
  and notification-service settings, and report-service's own HTTP API (`POST /api/reports/run`).

Several definitions (all inputs; an input set with a maintenance window and unknown-as-down; an explicit SRT input, UTC) are compared field
by field. Normalised: `meta.version` / `instance` / `served_by` (different products), `tr101290.exact_from` (the cluster has no exact
TR 101 290 counting yet: phase 2, both sides then report every TR 101 290 figure as approximate).

Needs RP_TEST_DB_URL (one scratch PostgreSQL for every service), the monolith ./src and the sibling services' src (repository checkout)."""
from __future__ import annotations

import json
import math
import re
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from .helpers import PG_URL, ROOT, Stub, config, scratch_store, serve

SERVICES = ROOT / "services"
try:
    for name in ("metrics-service", "alarm-service", "scte35-service", "health-service"):
        sys.path.insert(0, str(SERVICES / name / "src"))
    sys.path.insert(0, str(ROOT / "tests" / "cycle22"))
    import synth                                                     # noqa: E402
    from alarm_service.api import make_context as al_context        # noqa: E402
    from alarm_service.api import make_handler as al_handler        # noqa: E402
    from alarm_service.config import Config as AlConfig             # noqa: E402
    from alarm_service.store import PgStore as AlStore              # noqa: E402
    from health_service.store import PgStore as HsStore             # noqa: E402
    from metrics_service import log as mslog                        # noqa: E402
    from metrics_service.api import make_context as ms_context      # noqa: E402
    from metrics_service.api import make_handler as ms_handler      # noqa: E402
    from metrics_service.config import Config as MsConfig           # noqa: E402
    from metrics_service.reports import ReportRollup                # noqa: E402
    from metrics_service.spike import load_ops, ops_from_sqlite     # noqa: E402
    from metrics_service.store import PgStore as MsStore            # noqa: E402
    from scte35_service.api import make_context as sc_context       # noqa: E402
    from scte35_service.api import make_handler as sc_handler       # noqa: E402
    from scte35_service.config import Config as ScConfig            # noqa: E402
    from scte35_service.store import PgStore as ScStore             # noqa: E402
    from streamscope.notify import Notifier                         # noqa: E402
    from streamscope.reporting.api import ReportService             # noqa: E402
    from streamscope.store import Store                             # noqa: E402
    SIBLINGS = True
    import alarm_service.log
    import health_service.log
    import scte35_service.log
    for module in (mslog, alarm_service.log, scte35_service.log, health_service.log):
        module.QUIET = True
except Exception as exc:                                             # noqa: BLE001 - the image has neither the siblings nor the monolith src
    SIBLINGS = False
    WHY = repr(exc)

INPUTS = [i for i in (synth.DEFAULT_INPUTS if SIBLINGS else []) if i["id"] in ("sports1", "hbo", "hallmark", "rist-test")]
DAYS = 1.5
ZONE = "America/New_York"


class FakeManager:
    """The monolith's MonitorManager as tests/cycle22/helpers.FakeManager builds it, with the inputs enabled."""

    def __init__(self, work: Path, streams: list[dict[str, Any]]) -> None:
        import threading
        self.settings = {"database": str(work / "streamscope.db"), "streams": streams, "timezone": ZONE}
        self.store = Store(work / "streamscope.db")
        self.lock = threading.Lock()
        self.notifier = Notifier(work / "notifications.json", lambda: [], threaded=False)

    def streams(self) -> list[dict[str, Any]]:
        return [{"id": s["id"], "status": "running" if s.get("enabled", True) else "disabled"} for s in self.settings["streams"]]


def post(base: str, path: str, body: dict[str, Any]) -> tuple[int, Any]:
    req = urllib.request.Request(base + path, data=json.dumps(body).encode(), method="POST", headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def diff(a: Any, b: Any, path: str = "$", out: list[str] | None = None, tol: float = 1e-9) -> list[str]:
    out = [] if out is None else out
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b), key=str):
            if k not in a or k not in b:
                out.append(f"{path}.{k}: only in {'monolith' if k in a else 'report-service'}")
            else:
                diff(a[k], b[k], f"{path}.{k}", out, tol)
    elif isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            out.append(f"{path}: {len(a)} items vs {len(b)}")
        for i, (x, y) in enumerate(zip(a, b)):
            diff(x, y, f"{path}[{i}]", out, tol)
    elif isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(a, bool) and not isinstance(b, bool):
        if not math.isclose(float(a), float(b), rel_tol=tol, abs_tol=tol):
            out.append(f"{path}: {a!r} vs {b!r}")
    elif a != b:
        out.append(f"{path}: {a!r} vs {b!r}")
    return out


def normalise(report: dict[str, Any]) -> dict[str, Any]:
    report = json.loads(json.dumps(report, default=str))
    for key in ("version", "instance", "served_by", "generated"):        # generated: the run endpoint stamps its own clock
        report["meta"].pop(key, None)
    report["tr101290"].pop("exact_from", None)
    # the date from which flags were recorded is each installation's own upgrade time
    report["meta"]["data_notes"] = [re.sub(r" \(recorded from [^)]*\)", "", n) for n in report["meta"]["data_notes"]]
    return report


@unittest.skipUnless(PG_URL and SIBLINGS, "needs RP_TEST_DB_URL and a repository checkout (monolith src, sibling services)")
class GoldenParity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="rp-parity-"))
        cls.now = float(int(time.time() // 60) * 60)
        cls.end = cls.now - 300
        cls.start = cls.end - DAYS * 86400
        cls.spec = synth.generate(cls.tmp / "streamscope.db", cls.start, DAYS, INPUTS)
        cls._add_flags(cls.tmp / "streamscope.db", cls.start)
        # rist-test has data but is configured on neither side (an input deleted from the configuration without history)
        streams = [{**s, "enabled": True} for s in synth.config_streams(INPUTS) if s["id"] != "rist-test"]
        cls.streams = streams
        # ---------------- monolith
        cls.manager = FakeManager(cls.tmp, streams)
        cls.mono = ReportService(cls.manager)
        roll = cls.mono.rollup
        roll.sync_sources(cls.now)
        while roll.live(cls.now):
            pass
        while roll.backfill_once(cls.now):
            pass
        # ---------------- cluster stores, loaded from the same SQLite database
        sid = uuid.uuid4().hex[:8]
        cls.ms = MsStore(PG_URL, f"rp_ms_{sid}", pool_size=2)
        cls.ms.migrate()
        load_ops(cls.ms, ops_from_sqlite(cls.tmp / "streamscope.db"))
        for _ in range(20):
            if ReportRollup(cls.ms, clock=lambda: cls.now).run(600)["backfill_done"]:
                break
        db = sqlite3.connect(cls.tmp / "streamscope.db")
        cls.al = AlStore(PG_URL, f"rp_al_{sid}", 1_000_000_000, producer="alarm-service@test")
        cls.al.migrate()
        with cls.al._conn() as c, c.cursor() as cur:
            cur.executemany("INSERT INTO alarms (id, ts, stream_id, priority, code, message, pid, value, origin, src_seq) "
                            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'legacy', 0)",
                            db.execute("SELECT id, ts, stream_id, priority, code, message, pid, value FROM alarms").fetchall())
        cls.sc = ScStore(PG_URL, f"rp_sc_{sid}", 1_000_000_000)
        cls.sc.migrate()
        with cls.sc._conn() as c, c.cursor() as cur:
            cur.executemany("INSERT INTO scte35 (id, ts, stream_id, command, data, derived_exact, origin, kind, src_seq) "
                            "VALUES (%s, %s, %s, %s, %s, true, 'legacy', 'live', 0)",
                            db.execute("SELECT id, ts, stream_id, command, data FROM scte35").fetchall())
        cls.hs = HsStore(PG_URL, f"rp_hs_{sid}", pool_max=3, pool_api=1)
        cls.hs.migrate()
        with cls.hs.conn() as c, c.cursor() as cur:
            cur.executemany("INSERT INTO host_samples (node, ts, cpu, memory) VALUES ('lab', %s, %s, %s)",
                            db.execute("SELECT ts, cpu, memory FROM host_metrics").fetchall())
            cur.executemany("INSERT INTO events (ts, node, severity, source, code, message) VALUES (%s, 'lab', %s, %s, %s, %s)",
                            db.execute("SELECT ts, severity, source, code, message FROM events ORDER BY id").fetchall())
        db.close()
        # ---------------- cluster HTTP: the owners' real handlers, stubs for health (route), registry and notification settings
        cls.servers = []
        httpd, ms_url = serve(ms_handler(ms_context(MsConfig.from_env({"MS_DB_URL": "x", "MS_LEGACY_URL": "", "MS_PROBE_URL": ""}), cls.ms)))
        cls.servers.append(httpd)
        httpd, al_url = serve(al_handler(al_context(AlConfig.from_env({"AL_DB_URL": "x", "AL_LEGACY_URL": ""}), cls.al)))
        cls.servers.append(httpd)
        httpd, sc_url = serve(sc_handler(sc_context(ScConfig.from_env({"SC_DB_URL": "x", "SC_LEGACY_URL": ""}), cls.sc)))
        cls.servers.append(httpd)
        cls.health = Stub()
        cls.health.routes[("GET", "/v1/health/coverage")] = lambda q, _b: (200, json.loads(json.dumps(
            cls.hs.coverage(float(q["from"]), float(q["to"])), default=str)))
        cls.registry = Stub()
        cls.registry.routes[("GET", "/v1/sources")] = lambda q, _b: (200, {"sources": streams})
        cls.notify = Stub()
        cls.notify.routes[("GET", "/v1/notifications/settings")] = lambda q, _b: (200, {
            "timezone": {"mode": "server", "effective": ZONE}, "instance_name": "", "public_url": "", "email_destinations": []})
        from report_service.api import make_handler
        from report_service.metrics import Metrics
        from report_service.service import ClusterReportService
        cls.rp_store = scratch_store()
        cls.cfg = config(str(cls.tmp / "files"), metrics=ms_url, alarms=al_url, scte35=sc_url, health=cls.health.url, notify=cls.notify.url,
                         sources=cls.registry.url)
        cls.svc = ClusterReportService(cls.cfg, cls.rp_store, clock=lambda: cls.now)
        cls.svc.start()
        cls.svc.sync_sources(cls.now)
        httpd, cls.rp_url = serve(make_handler(cls.svc, cls.rp_store, Metrics("report_"), lambda: [], lambda: {}))
        cls.servers.append(httpd)
        # the same input set and maintenance windows on both sides (through each side's own validation)
        sets = {"id": "set00001", "name": "UDP", "inputs": ["sports1", "hbo"]}
        window = {"id": "win00001", "name": "Night work", "scope": {"inputs": ["hbo"]}, "recurrence": "none", "zone": ZONE,
                  "start": cls._local(cls.start + 0.55 * 86400), "end": cls._local(cls.start + 0.62 * 86400)}
        weekly_day = time.localtime(cls.start + 86400)
        weekly = {"id": "win00002", "name": "Weekly", "scope": {"sets": ["set00001"]}, "recurrence": "weekly", "zone": ZONE,
                  "weekday": weekly_day.tm_wday + 1, "at": "03:00", "duration_s": 1800}
        for svc in (cls.mono, None):
            for kind, doc in (("sets", sets), ("maintenance", window), ("maintenance", weekly)):
                if svc is not None:
                    svc.save(kind, doc)
                else:
                    status, body = post(cls.rp_url, f"/api/reports/{kind}", doc)
                    assert status == 200, body

    @staticmethod
    def _add_flags(path: Path, start: float) -> None:
        """What the 2.2.0 receiver writes: `metrics.ses_flags`. Sound missing for 90 s (down) and one of two sound tracks
        for 10 minutes (errored) on one input; the other inputs keep rows without flags, as from an older probe."""
        db = sqlite3.connect(path)
        if not any(r[1] == "ses_flags" for r in db.execute("PRAGMA table_info(metrics)")):
            db.execute("ALTER TABLE metrics ADD COLUMN ses_flags INTEGER")
        db.execute("UPDATE metrics SET ses_flags = CASE WHEN bitrate_bps > 0 THEN 0 ELSE 1 END WHERE stream_id = 'sports1'")
        for a, length, flags in ((start + 0.2 * 86400, 90, 64), (start + 0.3 * 86400, 600, 128), (start + 86400 - 100, 90, 64)):
            db.execute("UPDATE metrics SET ses_flags = ? WHERE stream_id = 'sports1' AND bitrate_bps > 0 AND ts >= ? AND ts < ?",
                       (flags, a, a + length))
        db.commit()
        db.close()

    @staticmethod
    def _local(ts: float) -> str:
        from datetime import datetime
        from zoneinfo import ZoneInfo
        return datetime.fromtimestamp(ts, ZoneInfo(ZONE)).strftime("%Y-%m-%dT%H:%M")

    @classmethod
    def tearDownClass(cls):
        for httpd in cls.servers:
            httpd.shutdown()
        for stub in (cls.health, cls.registry, cls.notify):
            stub.close()
        cls.svc.stop()
        for store, drop in ((cls.ms, cls.ms.drop_schema), (cls.rp_store, cls.rp_store.drop_schema)):
            try:
                drop()
            except Exception:                                   # noqa: BLE001
                pass
        for store, schema in ((cls.al, cls.al.schema), (cls.sc, cls.sc.schema)):
            with store._conn() as c:
                c.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        with cls.hs.conn() as c:
            c.execute(f'DROP SCHEMA IF EXISTS "{cls.hs.schema}" CASCADE')
        for closer in (cls.al.close, cls.sc.close, cls.hs.close, cls.rp_store.close, cls.ms.close_pool):
            try:
                closer()
            except Exception:                                   # noqa: BLE001
                pass
        cls.manager.store.db.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    # ------------------------------------------------------------------ helpers
    def both(self, definition: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        defn = self.mono.resolve({"definition": definition})
        mono = self.mono.report(defn, self.now)
        status, doc = post(self.rp_url, "/api/reports/run", {"definition": definition})
        self.assertEqual(status, 200, doc)
        return normalise(mono), normalise(doc["report"])

    def assert_same(self, definition: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        mono, cluster = self.both(definition)
        problems = diff(mono, cluster)
        self.assertEqual(problems, [], "\n".join(problems[:60]))
        return mono, cluster

    def custom(self, a: float, b: float) -> dict[str, Any]:
        return {"preset": "custom", "from": self._local(a), "to": self._local(b)}

    # ------------------------------------------------------------------ the golden comparisons
    def test_method_2_sees_the_flags_on_both_sides(self):
        definition = {"name": "Sound", "scope": {"inputs": ["sports1"]}, "range": self.custom(self.start + 1800, self.end - 3600)}
        mono, _ = self.assert_same(definition)
        sound = [o for o in mono["outages"] if o["reason"] == "no sound"]
        self.assertEqual(len(sound), 2)
        for o in sound:
            self.assertAlmostEqual(o["duration_s"], 90, delta=3)
        old, _ = self.assert_same({**definition, "options": {"availability_method": 1}})
        self.assertFalse([o for o in old["outages"] if o["reason"] == "no sound"])
        self.assertGreater(old["summary"]["availability_pct"], mono["summary"]["availability_pct"])

    def test_all_inputs_whole_history(self):
        mono, cluster = self.assert_same({"name": "All inputs", "scope": {"all": True}, "range": self.custom(self.start + 1800, self.end - 3600),
                                          "timezone": "settings"})
        s = mono["summary"]
        self.assertEqual(s["inputs"], 4)
        self.assertGreater(s["outages"], 4)
        # The common-cause outage of the two UDP inputs (about 30 min). The maintenance windows are relative to the clock, so at
        # some times of day they cover it; it is then planned work and rightly no incident.
        if not any(o["input"] == "hbo" and o["duration_s"] > 1000 and o["planned"] == "yes" for o in mono["outages"]):
            self.assertGreaterEqual(s["incidents"], 1)
        self.assertGreater(s["unknown_raw_s"], 0)                      # the monitor gap
        self.assertTrue(any(o["reason"] == "SRT/RIST reconnecting" for o in mono["outages"]))
        self.assertTrue(mono["alarms"]["total"] > 0 and mono["scte35"]["total"] > 0 and mono["transport"])
        self.assertTrue(mono["monitoring"]["starts"] >= 1 and mono["monitoring"]["cpu_p95"] is not None)
        self.assertGreaterEqual(len(mono["daily"]), 2)

    def test_input_set_with_maintenance_and_unknown_as_down(self):
        mono, _ = self.assert_same({"name": "UDP strict", "scope": {"sets": ["set00001"]}, "range": self.custom(self.start + 3600, self.end - 600),
                                    "options": {"unknown_as": "down", "outage_min_s": 20, "merge_gap_s": 3, "sla_target_pct": 99.0},
                                    "timezone": "settings"})
        self.assertGreater(mono["summary"]["planned_s"], 0)
        self.assertEqual([r["id"] for r in mono["sets"]], ["set00001"])

    def test_one_srt_input_in_utc_with_quarter_hour_rounding(self):
        self.assert_same({"name": "Hallmark", "scope": {"inputs": ["hallmark"]}, "timezone": "utc",
                          "range": {"preset": "custom", "from": self._utc(self.start + 7 * 3600 + 7 * 60), "to": self._utc(self.end - 2 * 3600 - 7 * 60)}})

    def test_live_period_ending_now(self):
        """Last 24 hours up to `now`: the not yet rolled tail on both sides, the trailing unknown time of the enabled inputs after their
        last sample, none for the unconfigured one. Called in-process on both sides with the same `now` (the HTTP run uses the wall clock)."""
        definition = {"name": "Live", "scope": {"all": True}, "range": {"preset": "last_24h"}, "timezone": "settings"}
        mono = normalise(self.mono.report(self.mono.resolve({"definition": definition}), self.now))
        cluster = normalise(self.svc.report(self.svc.resolve({"definition": definition}), self.now))
        problems = diff(mono, cluster)
        self.assertEqual(problems, [], "\n".join(problems[:60]))
        by_id = {i["id"]: i for i in mono["inputs"]}
        self.assertEqual(by_id["rist-test"]["status_now"], None)
        self.assertGreater(by_id["sports1"]["unknown_raw_s"], by_id["rist-test"]["unknown_raw_s"])

    def test_formats_render_from_the_cluster_report(self):
        status, doc = post(self.rp_url, "/api/reports/export", {"definition": {"name": "Export", "scope": {"all": True},
                                                                                "range": self.custom(self.start + 1800, self.end - 3600)},
                                                                 "formats": ["xlsx", "csv", "html"]})
        self.assertEqual(status, 202, doc)
        run_id = doc["run_id"]
        for _ in range(200):
            with urllib.request.urlopen(f"{self.rp_url}/api/reports/runs/{run_id}", timeout=30) as resp:
                run = json.loads(resp.read())
            if run["status"] in ("done", "failed"):
                break
            time.sleep(0.1)
        self.assertEqual(run["status"], "done", run)
        self.assertEqual(sorted(f["format"] for f in run["files"]), ["csv", "html", "xlsx"])
        with urllib.request.urlopen(f"{self.rp_url}/api/reports/runs/{run_id}/file?format=xlsx", timeout=30) as resp:
            self.assertIn("attachment", resp.headers["Content-Disposition"])
            self.assertEqual(resp.read()[:2], b"PK")

    @staticmethod
    def _utc(ts: float) -> str:
        return time.strftime("%Y-%m-%dT%H:%M", time.gmtime(ts))


if __name__ == "__main__":
    unittest.main()
