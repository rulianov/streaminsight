"""Availability method 2 in the single container: SQLite samples -> rollup -> report, history, migration and rollback."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from pathlib import Path

from streamscope import service_state as ss
from streamscope.notify import Notifier
from streamscope.reporting.api import ReportService
from streamscope.store import Store

ROOT = Path(__file__).resolve().parents[3]
NOW = float(int(time.time() // 900) * 900)
FIRST = NOW - 3 * 3600
STREAMS = [{"id": "a", "name": "A", "url": "udp://239.0.0.1:5000", "enabled": True}]


def utc(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M", time.gmtime(ts))


RANGE = {"preset": "custom", "from": utc(FIRST), "to": utc(NOW - 900)}


def add_column(path: Path) -> None:
    """The schema fixture for the column the 2.2.0 receiver adds and writes (another package)."""
    db = sqlite3.connect(path)
    if not any(r[1] == "ses_flags" for r in db.execute("PRAGMA table_info(metrics)")):
        db.execute("ALTER TABLE metrics ADD COLUMN ses_flags INTEGER")
    db.commit()
    db.close()


class Manager:
    def __init__(self, work: Path) -> None:
        self.settings = {"database": str(work / "streamscope.db"), "streams": STREAMS, "timezone": "UTC"}
        self.store = Store(work / "streamscope.db")
        self.lock = threading.Lock()
        self.notifier = Notifier(work / "notifications.json", lambda: [], threaded=False)

    def streams(self):
        return [{"id": "a", "status": "running"}]


def samples(manager: Manager, first: float, seconds: int, silent=range(0), no_sound=range(0), flags: bool = True) -> None:
    for i in range(seconds):
        manager.store.metric("a", {"sampled_at": first + i, "bitrate_bps": 0.0 if i in silent else 5e6, "packets": i * 1000,
                                   "cc_errors": 0, "tei_errors": 0, "sync_errors": 0, "rtp_loss": 0,
                                   "pcr_interval_max_ms": 30.0, "network": {}})
    if flags:
        add_column(Path(manager.settings["database"]))
        db = manager.store.db
        db.execute("UPDATE metrics SET ses_flags = CASE WHEN bitrate_bps > 0 THEN 0 ELSE 1 END WHERE ts >= ? AND ts < ?",
                   (first, first + seconds))
        db.execute("UPDATE metrics SET ses_flags = ? WHERE ts >= ? AND ts < ?",
                   (ss.NO_AUDIO, first + no_sound.start, first + no_sound.stop))
        db.commit()


def roll(service: ReportService, now: float = NOW) -> None:
    while service.rollup.live(now):
        pass
    while service.rollup.backfill_once(now):
        pass


def report(service: ReportService, now: float = NOW, **options):
    definition = service.resolve({"definition": {"name": "r", "range": RANGE, "timezone": "utc", "options": options}})
    return service.report(definition, now)


class Docker(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="si-2c-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_down_for_sound_from_live_tail_rollup_and_backfill_alike(self):
        manager = Manager(self.tmp)
        self.addCleanup(manager.store.db.close)
        samples(manager, FIRST, 3 * 3600, silent=range(3000, 3009), no_sound=range(1000, 1060))
        service = ReportService(manager)
        service.rollup.sync_sources(NOW)
        tail = report(service)          # nothing rolled up yet
        roll(service)
        rolled = report(service)
        for doc in (tail, rolled):
            self.assertEqual([(o["duration_s"], o["reason"]) for o in doc["outages"]], [(60.0, "no sound")])
            self.assertEqual(doc["summary"]["down_s"], 60.0)
            self.assertEqual((doc["summary"]["glitches"], doc["summary"]["errored_s"]), (1, 9.0))
        self.assertEqual(rolled["meta"]["data_notes"], [n for n in rolled["meta"]["data_notes"] if "flags" not in n])
        self.assertEqual(report(service, availability_method=1)["summary"]["down_s"], 0.0)     # 9 s: no outage in 2.1.0

    def test_a_database_without_the_column_counts_signal_loss(self):
        manager = Manager(self.tmp)
        self.addCleanup(manager.store.db.close)
        samples(manager, FIRST, 3 * 3600, silent=range(1000, 1060), flags=False)
        service = ReportService(manager)
        roll(service)
        doc = report(service)
        self.assertEqual([(o["duration_s"], o["reason"]) for o in doc["outages"]], [(60.0, "no packets")])
        self.assertTrue(any("per-second flags" in n for n in doc["meta"]["data_notes"]))

    def test_rows_without_method_2_fall_back_and_are_computed_later(self):
        manager = Manager(self.tmp)
        self.addCleanup(manager.store.db.close)
        samples(manager, FIRST, 3 * 3600, silent=range(5000, 5030), no_sound=range(1000, 1060))
        service = ReportService(manager)
        roll(service)
        db = manager.store.db
        db.execute("UPDATE rpt_15m SET err_only_s = NULL")        # as 2.1.0 wrote them
        db.execute("DELETE FROM rpt_ses")
        db.commit()
        old = report(service)
        self.assertEqual([o["duration_s"] for o in old["outages"]], [30.0])          # stored signal outages only
        steps = 0
        while service.rollup.ses_backfill_once(NOW):
            steps += 1
            self.assertLess(steps, 20)
        self.assertEqual(db.execute("SELECT count(*) FROM rpt_15m WHERE err_only_s IS NULL").fetchone()[0], 0)
        self.assertEqual([o["duration_s"] for o in report(service)["outages"]], [60.0, 30.0])

    def test_history_delete_and_prune_cover_the_new_table(self):
        manager = Manager(self.tmp)
        self.addCleanup(manager.store.db.close)
        samples(manager, FIRST, 3600, no_sound=range(1000, 1060))
        service = ReportService(manager)
        roll(service)
        self.assertTrue(service.rs.ses(0, NOW))
        self.assertGreater(service.rs.prune(NOW + 10, NOW)["rpt_ses"], 0)
        roll(service)
        self.assertIn("rpt_ses", manager.store.delete_stream_history("a")["report_aggregates_deleted"])


class Upgrade(unittest.TestCase):
    """2.1.0 database -> 2.2.0 -> 2.1.0 again (rollback) -> 2.2.0 again, with the real 2.1.0 code."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="si-2c-old-"))
        archive = cls.tmp / "old.tar"
        done = subprocess.run(["git", "-C", str(ROOT), "archive", "-o", str(archive), "v2.1.0", "src"],
                              capture_output=True, check=False)
        if done.returncode:
            shutil.rmtree(cls.tmp, ignore_errors=True)
            raise unittest.SkipTest("the v2.1.0 tag is not available")
        with tarfile.open(archive) as tar:
            tar.extractall(cls.tmp / "old", filter="data")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def old(self, first: float, seconds: int, now: float) -> dict:
        env = {**os.environ, "PYTHONPATH": str(self.tmp / "old" / "src")}
        done = subprocess.run([sys.executable, str(Path(__file__).with_name("old_client.py")),
                               str(self.tmp / "streamscope.db"), str(first), str(seconds), str(now), RANGE["from"],
                               RANGE["to"]], env=env, capture_output=True, text=True, timeout=300, check=False)
        self.assertEqual(done.returncode, 0, done.stderr)
        out = json.loads(done.stdout.strip().splitlines()[-1])
        self.assertIn(str(self.tmp / "old"), out["version_file"])
        return out

    def new(self, now: float) -> tuple[Manager, ReportService]:
        manager = Manager(self.tmp)
        service = ReportService(manager)
        roll(service, now)
        while service.rollup.ses_backfill_once(now):
            pass
        return manager, service

    def test_upgrade_rollback_and_second_upgrade(self):
        then = FIRST + 3600 + 1800                  # the first upgrade, half an hour after the first hour of samples
        self.assertEqual(self.old(FIRST, 3600, then)["down_s"], 60.0)
        manager, service = self.new(then)
        add_column(self.tmp / "streamscope.db")
        down = [report(service, then, availability_method=m)["summary"]["down_s"] for m in (2, 1)]
        self.assertEqual(down, [60.0, 60.0])
        service.save("definitions", {"name": "saved by 2.2.0", "options": {"availability_method": 1}})
        manager.store.db.close()
        # rollback: 2.1.0 writes samples and aggregates into the migrated database and reads the 2.2.0 documents
        self.assertEqual(self.old(FIRST + 5400, 3600, NOW)["down_s"], 120.0)
        manager, service = self.new(NOW)
        self.addCleanup(manager.store.db.close)
        self.assertEqual(manager.store.db.execute("SELECT count(*) FROM rpt_15m WHERE err_only_s IS NULL").fetchone()[0], 0)
        self.assertEqual(report(service)["summary"]["down_s"], 120.0)


if __name__ == "__main__":
    unittest.main()
