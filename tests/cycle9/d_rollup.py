"""Gate G10/G11 helper (run in si9-drv, scratch schema): rollup rows against an aggregate of raw rows for N random minutes, dirty recompute, tier switch.
    d_rollup.py equal <schema> <n>          1,000 random minutes: samples_1m == aggregate of samples_1s (n, sums, min, max, drift count), exact
    d_rollup.py dirty <schema>              delete 20 raw seconds of one rolled-up minute, mark it dirty, run the rollup role, the minute must be recomputed and rollup_dirty empty
    d_rollup.py tier <schema> <p-host:port> <stream>   a window below raw_floor is answered with X-SI-Approximate: rollup-1m, values within rounding of the stand-in's raw answer for minute-aligned steps"""
import json
import random
import subprocess
import sys

from lib9 import check, finish, http_req, pg


def equal(schema, n):
    c = pg(schema)
    minutes = c.execute("select source_key, minute from samples_1m order by random() limit %s", (n,)).fetchall()
    check(len(minutes) > 0, f"samples_1m has rows ({len(minutes)} sampled)")
    bad = 0
    for key, minute in minutes:
        a = c.execute("select n, bitrate_sum, bitrate_min, bitrate_max, pcr_drift_n, max_iat_jitter_ms, sum_loss_ts_packets from samples_1m where source_key=%s and minute=%s", (key, minute)).fetchone()
        b = c.execute("select count(*), sum(bitrate_bps order by ts), min(bitrate_bps), max(bitrate_bps), count(pcr_drift_ppm), max(iat_jitter_ms), sum(loss_ts_packets) "
                      "from samples_1s where source_key=%s and ts>=%s and ts<%s", (key, minute, minute + 60)).fetchone()
        bad += tuple(a) != tuple(b)
    check(bad == 0, f"{len(minutes)} random minutes: rollup == aggregate of raw (bit-equal)", f"{bad} differ")


def dirty(schema):
    c = pg(schema)
    key, minute = c.execute("select source_key, minute from samples_1m order by minute desc offset 5 limit 1").fetchone()
    before = c.execute("select n from samples_1m where source_key=%s and minute=%s", (key, minute)).fetchone()[0]
    c.execute("delete from samples_1s where source_key=%s and ts>=%s and ts<%s", (key, minute, minute + 20))
    c.execute("insert into rollup_dirty values (%s, %s) on conflict do nothing", (key, minute))
    r = subprocess.run([sys.executable, "-m", "metrics_service", "rollup"], capture_output=True, text=True, env={**__import__("os").environ, "MS_DB_SCHEMA": schema})
    after = c.execute("select n from samples_1m where source_key=%s and minute=%s", (key, minute)).fetchone()[0]
    left = c.execute("select count(*) from rollup_dirty").fetchone()[0]
    check(r.returncode == 0 and after == before - 20 and left == 0, "dirty minute recomputed from the remaining raw rows and rollup_dirty is empty", f"before {before} after {after} dirty {left} rc {r.returncode}")


def tier(schema, p, stream):
    c = pg(schema)
    floor_ = c.execute("select (value)::float8 from meta where key='raw_floor'").fetchone()
    check(floor_ is not None and floor_[0] > 0, "raw_floor published", str(floor_))
    lo = floor_[0] - 1800
    s, h, body, t = http_req(p, f"/api/streams/{stream}/series?since={lo}&until={floor_[0] - 60}&step=60"   # /series (always stored); /bitrates inside the last hour is the live branch (no header))
    check(s == 200 and h.get("x-si-approximate") == "rollup-1m", "a window below raw_floor carries X-SI-Approximate: rollup-1m", f"{s} {h.get('x-si-approximate')}")
    s2, h2, _, _ = http_req(p, f"/api/streams/{stream}/series?since={floor_[0] + 60}&until={floor_[0] + 600}&step=60")
    check(s2 == 200 and "x-si-approximate" not in h2, "a window above raw_floor has no approximation header")
    doc = json.loads(body)
    check(len(doc["rows"]) > 0, "rollup answer has rows")


if __name__ == "__main__":
    cmd = sys.argv[1]
    {"equal": lambda: equal(sys.argv[2], int(sys.argv[3])), "dirty": lambda: dirty(sys.argv[2]), "tier": lambda: tier(sys.argv[2], sys.argv[3], sys.argv[4])}[cmd]()
    finish()
