"""Cycle 19 WS3: Health page alert rule, receivers Telemetry column and the Disk usage band model, run with node on the REAL functions extracted
from app.js (healthAlerts, telemetryCell, storageModel and the formatters they use); static markup and theme checks. The browser shots are in
tests/cycle19/ui/shots (tests/cycle19/ui/run_local.py)."""
import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "src/streamscope/static"
JS = (STATIC / "app.js").read_text()
CSS = (STATIC / "styles.css").read_text()
INDEX = (STATIC / "index.html").read_text()
GB = 1_000_000_000


def block(name: str) -> str:
    """Source of `function name(...) {...}` or `const name = ...;` from app.js (brace / parenthesis matching)."""
    m = re.search(rf"^(function {name}\(|const {name} = )", JS, re.M)
    if not m:
        raise AssertionError(f"{name} not found in app.js")
    i, depth, opened = m.start(), 0, False
    while i < len(JS):
        ch = JS[i]
        if ch in "({[":
            depth += 1
            opened = True
        elif ch in ")}]":
            depth -= 1
        if opened and depth == 0 and (JS[m.start():m.start() + 8] == "function" and ch == "}" or ch == ";" or (ch == "\n" and JS[m.start():m.start() + 5] == "const" and JS[i - 1] == ";")):
            return JS[m.start():i + 1]
        i += 1
    raise AssertionError(f"unterminated {name}")


PRELUDE = "let clockFormat = 'auto';\n" + "\n".join(block(n) for n in ("fmtBytes", "clockOptions", "fmtClock", "fmtTime", "fmtNum")) + "\n" + \
          "\n".join(block(n) for n in ("healthAlerts", "healthClock", "telemetryCell", "healthAgo", "storageModel"))


def node(expr: str):
    if not shutil.which("node"):
        raise unittest.SkipTest("node not available")
    script = PRELUDE + f"\nprocess.stdout.write(JSON.stringify({expr}));\n"
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    if out.returncode:
        raise AssertionError(out.stderr)
    return json.loads(out.stdout)


NOW = 1_795_400_000
BASE = {"at": NOW - 2, "cpu": {"percent": 10}, "memory": {"used_percent": 40}, "disks": [], "inputs": {"socket_drops_recent": 0, "live": 2, "enabled": 2},
        "telemetry_window_s": 600}


def health(receivers, **extra):
    return {**BASE, "receivers": receivers, **extra}


def rec(**kw):
    return {"id": "SPORTS1-VVC", "lag_ms": 1, "snapshot_age_s": 0.3, "telemetry_error": "", **kw}


class Alerts(unittest.TestCase):
    def alerts(self, h):
        return node(f"healthAlerts({json.dumps(h)}, {NOW})")

    def test_the_lab_case_lifetime_16_recent_0_gives_no_alert(self):
        self.assertEqual(self.alerts(health([rec(telemetry_drops=16, telemetry_drops_recent=0, telemetry_drops_last_at=None)])), [])

    def test_recent_loss_alerts_with_the_window(self):
        self.assertEqual(self.alerts(health([rec(telemetry_drops=19, telemetry_drops_recent=3, telemetry_drops_last_at=NOW - 30)])),
                         ["SPORTS1-VVC: 3 receiver update(s) lost in the last 10 min (telemetry incomplete)."])

    def test_old_server_payload_keeps_the_old_rule(self):
        self.assertEqual(self.alerts(health([rec(telemetry_drops=16)])), ["SPORTS1-VVC: telemetry is incomplete."])
        self.assertEqual(self.alerts(health([rec(telemetry_drops=0)])), [])

    def test_telemetry_error_alerts(self):
        self.assertEqual(self.alerts(health([rec(telemetry_drops=0, telemetry_drops_recent=0, telemetry_error="Receiver heartbeat timed out")])),
                         ["SPORTS1-VVC: telemetry error (Receiver heartbeat timed out)."])

    def test_the_other_rules_are_unchanged(self):
        h = health([rec(telemetry_drops=0, telemetry_drops_recent=0, lag_ms=900, snapshot_age_s=9)], at=NOW - 60,
                   cpu={"percent": 95}, memory={"used_percent": 91}, disks=[{"label": "Captures", "free_bytes": 1024 ** 3, "used_percent": 50}],
                   inputs={"socket_drops_recent": 2, "live": 1, "enabled": 2})
        self.assertEqual(self.alerts(h), [
            "Health sample is stale.", "Host CPU usage is above 90%.", "Available memory is below 10%.", "Captures: low disk space (1.00 GiB free).",
            "UDP receiver is currently dropping packets.", "1 enabled input(s) have no live signal.",
            "SPORTS1-VVC: receiver is 900 ms behind packet arrival.", "SPORTS1-VVC: receiver status is stale."])


class TelemetryColumn(unittest.TestCase):
    def cell(self, r):
        return node(f"telemetryCell({json.dumps(r)}, {NOW})")

    def test_states(self):
        self.assertEqual(self.cell(rec(telemetry_drops=0, telemetry_drops_recent=0)), {"text": "ok", "cls": ""})
        self.assertEqual(self.cell(rec(telemetry_drops=16, telemetry_drops_recent=0)), {"text": "ok · 16 lost earlier", "cls": "tele-earlier"})
        c = self.cell(rec(telemetry_drops=16, telemetry_drops_recent=0, telemetry_drops_last_at=NOW - 3600))
        self.assertRegex(c["text"], r"^ok · 16 lost earlier \(last .+\)$")
        c = self.cell(rec(telemetry_drops=19, telemetry_drops_recent=3, telemetry_drops_last_at=NOW - 30))
        self.assertEqual(c["cls"], "tele-recent")
        self.assertRegex(c["text"], r"^3 lost · last \d")
        self.assertEqual(self.cell(rec(telemetry_error="boom")), {"text": "boom", "cls": "tele-error"})
        self.assertEqual(self.cell(rec(telemetry_drops=5)), {"text": "5 updates lost", "cls": ""})       # old server


def lab_storage():
    """The lab of design B.1: /tsanalyser ext4, 105.1 GB, used 73.2 GB, six StreamInsight categories (38.9 GB), ~34 GB not attributed."""
    cats = [("captures", "Captures", 2.1), ("uploads", "Uploads", 8.6), ("pq", "PQ files", 1.7), ("cache", "Media cache", 14.4),
            ("database", "Database", 6.8), ("data_other", "Other in data directory", 5.3)]
    total, used, free = 105.1 * GB, 73.2 * GB, 26.5 * GB
    app = sum(b for _, _, b in cats) * GB
    rows = [{"key": k, "label": label, "path": f"/tsanalyser/lib/streamscope/{k}", "fs": "fs:2065", "bytes": b * GB, "apparent_bytes": b * GB,
             "files": 100, "complete": True, "unreadable": 0, "live": k == "database", "share_fs_percent": round(100 * b * GB / total, 1),
             "share_app_percent": round(100 * b * GB / app, 1),
             **({"children": [{"name": "proxy", "label": "MP4 proxies", "bytes": 12.1 * GB}, {"name": "frames", "label": "Decoded frames", "bytes": 2.13 * GB}]}
                if k == "cache" else {})} for k, label, b in cats]
    return {"state": "ok", "error": "", "scanned_at": NOW - 180, "duration_s": 0.21, "entries": 14392, "complete": True, "interval_s": 300,
            "next_at": NOW + 120, "app_bytes": app,
            "filesystems": [{"id": "fs:2065", "mount": "/tsanalyser", "fstype": "ext4", "total_bytes": total, "used_bytes": used, "free_bytes": free,
                             "reserved_bytes": 5.36 * GB, "used_percent": 73.4, "attributed_bytes": app, "other_bytes": used - app,
                             "categories": [c[0] for c in cats]}],
            "categories": rows}


class StorageModel(unittest.TestCase):
    def model(self, storage):
        return node(f"storageModel({json.dumps(storage)}, {NOW})")

    def test_lab_fixture(self):
        m = self.model(lab_storage())
        self.assertEqual(len(m["filesystems"]), 1)
        fs = m["filesystems"][0]
        self.assertEqual(len(fs["rows"]), 7)                                  # six categories + Not attributed
        other = fs["rows"][-1]
        self.assertEqual(other["label"], "Not attributed")
        self.assertAlmostEqual(other["bytes"] / GB, 34.3, delta=0.1)
        self.assertIn("backups", other["hint"])
        self.assertEqual(fs["title"], "/tsanalyser · ext4 · 97.88 GiB")
        self.assertEqual([s["key"] for s in fs["segments"]][-3:], ["other", "free", "reserved"])
        self.assertEqual(len({s["cls"] for s in fs["segments"][:6]}), 6)       # one colour per category
        self.assertAlmostEqual(sum(s["pct"] for s in fs["segments"][:-1]), 100 * (73.2 + 26.5) / 105.1, delta=0.01)
        self.assertEqual(m["meta"], "Sizes from a scan 3 min ago (0.2 s, 14,392 files); next in 2 min.")
        self.assertEqual(m["services"], [])

    def test_fallbacks_incomplete_error_pending_and_nfs(self):
        self.assertIsNone(self.model(None))
        s = lab_storage()
        s["complete"] = False
        s["categories"][3]["complete"] = False
        m = self.model(s)
        self.assertIn("lower bounds", m["meta"])
        self.assertTrue(m["filesystems"][0]["rows"][3]["lower"])
        s["state"], s["error"] = "error", "disk usage scan did not finish in 70 s"
        self.assertIn("Last scan failed: disk usage scan did not finish in 70 s.", self.model(s)["meta"])
        self.assertTrue(self.model({"state": "pending", "scanned_at": None, "filesystems": [], "categories": []})["meta"].startswith("Measuring"))
        s = lab_storage()
        s["filesystems"][0].update(fstype="nfs4", label="pvc:si-media")
        s["categories"].append({"key": "postgres", "label": "PostgreSQL", "path": "si-pg", "fs": None, "bytes": GB, "files": None})
        m = self.model(s)
        self.assertTrue(m["filesystems"][0]["title"].startswith("pvc:si-media · NFS share"))
        self.assertEqual([r["key"] for r in m["services"]], ["postgres"])


class Markup(unittest.TestCase):
    def test_band_ids_and_legacy_table_kept(self):
        for needed in ('id="health-storage-band"', "<h2>Disk usage</h2>", 'id="health-storage-meta"', 'id="health-filesystems"', 'id="health-storage"',
                       'id="health-disks-legacy"', 'id="health-disks"', "<th>Share of disk</th>", "Share of StreamInsight data"):
            self.assertIn(needed, INDEX)
        self.assertNotIn("<h2>Disk space</h2>", INDEX)

    def test_load_health_uses_the_pure_functions(self):
        body = JS[JS.index("async function loadHealth()"):JS.index("async function loadHealth()") + 6000]
        self.assertIn("healthAlerts(h)", body)
        self.assertIn("renderStorage(h)", body)
        self.assertIn("telemetryCell(r)", body)
        self.assertNotIn("telemetry is incomplete", body)

    def test_disk_tokens_in_light_and_both_dark_blocks_and_no_literal_colours_in_the_new_rules(self):
        names = ["--disk-%d" % i for i in range(1, 9)] + ["--disk-other", "--disk-free", "--disk-reserved"]
        light = CSS[:CSS.index("/* Dark theme")]
        dark = CSS[CSS.index(":root[data-theme='dark']"):CSS.index("@media (prefers-color-scheme: dark)")]
        media = CSS[CSS.index("@media (prefers-color-scheme: dark)"):]
        media = media[:media.index("\n}\n")]
        values = {}
        for label, part in (("light", light), ("dark", dark), ("media", media)):
            values[label] = dict(re.findall(r"(--disk-[a-z0-9]+):\s*([^;]+);", part))
            self.assertEqual(sorted(values[label]), sorted(names), label)
        self.assertEqual(values["dark"], values["media"])
        self.assertNotEqual(values["light"], values["dark"])
        rules = CSS[CSS.index("/* Cycle 19:"):CSS.index("#health-receivers .tele-error")]
        self.assertIsNone(re.search(r"#[0-9a-fA-F]{3,8}\b|rgba?\(", rules))

    def test_js_parses(self):
        if not shutil.which("node"):
            self.skipTest("node not available")
        subprocess.run(["node", "--check", str(STATIC / "app.js")], check=True)


if __name__ == "__main__":
    unittest.main()
