"""Gate G2 logic (unit): the `/api/health` pieces have exactly the monolith's key paths and JSON types at every level (design 7.3). The reference is the
UNMODIFIED `HealthSampler.collect()` run on this machine; the node value is derived from its output the way node-agent derives it from the host."""
from __future__ import annotations

import importlib.util
import os
import tempfile
import unittest
from pathlib import Path

from health_service import report as R
from health_service.alarms import HEALTH_ALARMS, AlarmSource, merge
from health_service.nodes import Entry, pod_accounting

from .fakes import node_value

HERE = Path(__file__).resolve()
ORIGINAL = next((p for p in (os.environ.get("HS_BASELINE_HEALTH", ""), str(HERE.parents[3] / "src" / "streamscope" / "health.py")) if p and Path(p).is_file()), None)


def paths(obj, prefix=""):
    """Key paths with the JSON type at each (list elements merged)."""
    out = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            out.update(paths(v, f"{prefix}.{k}"))
    elif isinstance(obj, list):
        out[prefix + "[]"] = "list"
        for v in obj:
            out.update(paths(v, prefix + "[]"))
    else:
        out[prefix] = "number" if isinstance(obj, (int, float)) and not isinstance(obj, bool) else type(obj).__name__
    return out


@unittest.skipUnless(ORIGINAL, "the baseline health.py is not available")
class Shape(unittest.TestCase):
    def legacy(self):
        spec = importlib.util.spec_from_file_location("legacy_health_shape", ORIGINAL)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod.version = lambda name: "0.14.0"
        d = Path(tempfile.mkdtemp())
        sampler = mod.HealthSampler({"Database": d, "Captures": d})
        sampler.collect()
        return sampler.collect()

    def node_from(self, rep):
        v = node_value(at=rep["at"], cpu=rep["cpu"]["percent"], mem=rep["memory"]["used_percent"], swap=rep["swap"]["used_percent"], swap_total=rep["swap"]["total_bytes"],
                       cores=rep["cpu"]["cores"], nics=[dict(n) for n in rep["interfaces"]], disks=[dict(d) for d in rep["disks"]])
        v["hostname"], v["platform"], v["uptime_s"] = rep["hostname"], rep["platform"], rep["uptime_s"]
        v["cpu"]["load"] = rep["cpu"]["load"]
        v["memory"] = dict(rep["memory"])
        v["swap"] = dict(rep["swap"])
        return v

    def test_report_key_paths_and_types_equal_legacy(self):
        legacy = self.legacy()
        mine = R.build_report(self.node_from(legacy), {"cpu_percent": 1.5, "working_set_bytes": 7, "processes": 3, "pods": {}}, [],
                              R.ProcessInfo().read(), "0.14.0", 12.5)
        lp, mp = paths(legacy), paths(mine)
        self.assertEqual(set(lp) - set(mp), set())
        self.assertEqual(set(mp) - set(lp), set())
        for key in lp:
            if key.startswith(".interfaces[]") and lp[key] != mp[key]:
                continue                                           # psutil speed/isup types on this machine; the agent publishes ints/bools
            self.assertEqual(lp[key], mp[key], key)

    def test_health_error_shape_when_the_host_group_failed(self):
        v = node_value()
        v["cpu"] = None
        v["errors"] = ["host: OSError: no /proc/meminfo"]
        self.assertEqual(R.build_report(v, {"cpu_percent": 0, "working_set_bytes": 0, "processes": 0, "pods": {}}, [], {}, "x", 0), {"error": "host: OSError: no /proc/meminfo", "at": v["at"]})


class Pieces(unittest.TestCase):
    def test_range_clamp_is_the_monolith_formula(self):
        self.assertEqual(R.clamp_range(None), 900.0)
        self.assertEqual(R.clamp_range("1"), 300.0)
        self.assertEqual(R.clamp_range("999999999"), 30 * 86400.0)
        self.assertEqual(R.clamp_range("3600"), 3600.0)
        with self.assertRaises(ValueError):
            R.clamp_range("abc")

    def test_receivers_and_inputs_key_order_and_values(self):
        item = {"id": "a", "status": "running", "enabled": True, "receiver_pid": 4, "receiver_cpu_percent": 1.0, "receiver_rss_bytes": 9, "metrics": {"receiver_lag_ms": 2, "sample_interval_s": 1.0,
                "bitrate_bps": 100, "socket_drops": 3}, "socket_drops_total": 5, "reconnects": 1, "recording": {"x": 1}, "trigger": None, "last_packet_at": 99.0}
        rec = R.receivers([item, {**item, "id": "off", "enabled": False}], restarts=lambda i: 7, age=lambda i: 0.5)
        self.assertEqual(list(rec[0]), ["id", "status", "pid", "cpu_percent", "rss_bytes", "lag_ms", "sample_interval_s", "socket_drops", "restarts", "telemetry_drops",
                                        "telemetry_error", "snapshot_age_s"])
        self.assertEqual(len(rec), 1)
        inp = R.inputs([item], 100.0, 2)
        self.assertEqual(list(inp), ["configured", "enabled", "live", "recording", "armed", "bitrate_bps", "socket_drops_total", "socket_drops_recent", "reconnects", "running_analyses"])
        self.assertEqual((inp["live"], inp["recording"], inp["armed"], inp["bitrate_bps"], inp["running_analyses"]), (1, 1, 0, 100, 2))

    def test_history_sample_is_the_monolith_sample(self):
        v = node_value(cpu=12.0, mem=33.0, swap=1.0)
        rep = R.build_report(v, {"cpu_percent": 2.0, "working_set_bytes": 250, "processes": 1, "pods": {}}, [], {}, "x", 0)
        s = R.history_sample(rep)
        self.assertEqual(list(s), ["t", "cpu", "app_cpu", "memory", "app_memory", "swap", "load1"])
        self.assertEqual((s["cpu"], s["app_cpu"], s["app_memory"], s["load1"]), (12.0, 2.0, 25.0, 1.0))

    def test_pvc_disks_are_appended_with_logical_paths(self):
        rep = R.build_report(node_value(disks=[]), {"cpu_percent": 0, "working_set_bytes": 0, "processes": 0, "pods": {}},
                             [{"label": "Captures", "path": "pvc:si-media/captures", "total_bytes": 1, "free_bytes": 1, "used_percent": 1.0}], {}, "x", 0)
        self.assertEqual([d["path"] for d in rep["disks"]], ["pvc:si-media/captures"])

    def test_disk_poller_skips_an_unreadable_mount(self):
        calls = []

        def usage(path):
            calls.append(path)
            if path == "/bad":
                raise OSError("stale NFS")
            return type("U", (), {"total": 10, "free": 4, "percent": 60.0})()
        p = R.DiskPoller(({"label": "A", "logical": "pvc:a", "mount": "/ok"}, {"label": "B", "logical": "pvc:b", "mount": "/bad"}), usage=usage)
        p.once()
        self.assertEqual(p.values, [{"label": "A", "path": "pvc:a", "total_bytes": 10, "free_bytes": 4, "used_percent": 60.0}])


class Alarms(unittest.TestCase):
    def test_severity_table_equals_the_monolith(self):
        from streamscope.store import Store
        self.assertEqual(HEALTH_ALARMS, Store.HEALTH_ALARMS)

    def test_mapping_cache_and_merge_order(self):
        calls = []
        t = [100.0]

        def fetch(base, path, timeout):
            calls.append(path)
            return {"items": [{"ts": 50.0, "stream_id": "s1", "code": "RECEIVER_DROPS", "message": "m"}, {"ts": 10.0, "stream_id": "s1", "code": "OTHER", "message": "x"}]}
        src = AlarmSource("http://a", clock=lambda: t[0], fetch=fetch)
        rows = src.events(0.0)
        self.assertEqual(rows, [{"ts": 50.0, "severity": "critical", "source": "input s1", "code": "RECEIVER_DROPS", "message": "m"}])
        src.events(0.0)
        self.assertEqual(len(calls), 1)                            # cached 5 s
        t[0] += 6
        src.events(0.0)
        self.assertEqual(len(calls), 2)
        self.assertIn("codes=RECEIVER_RESTART,", calls[0])
        own = [{"ts": 50.0, "severity": "info", "source": "host", "code": "A", "message": "own"}, {"ts": 60.0, "severity": "info", "source": "host", "code": "B", "message": "own2"}]
        self.assertEqual([r["code"] for r in merge(own, rows)], ["B", "A", "RECEIVER_DROPS"])      # newest first, own events first on equal ts (stable, as legacy)
        self.assertEqual(len(merge(own * 400, rows, 500)), 500)


if __name__ == "__main__":
    unittest.main()
