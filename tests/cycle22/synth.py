"""Synthetic monitoring history for cycle 22 tests and the local verification (no network, no real stream).

`generate(db_path, start, days, inputs, ...)` writes per-second `metrics` rows (with jitter), outages (bitrate 0), monitor
gaps (no rows for any input), CC/TEI errors, alarms (NO_SIGNAL every 10 s of an outage, CC_ERROR, PTS_ERROR, ...), SCTE-35
events, SRT minute rows, host samples and SERVICE_START/STOP events, through plain SQLite inserts into a database created by
the monolith `Store` (so the schema is the real one).

    PYTHONPATH=src python3 tests/cycle22/synth.py /tmp/x/streamscope.db --days 5 --inputs 6
"""
from __future__ import annotations

import argparse
import random
import sqlite3
import sys
import time
import zlib
from pathlib import Path
from typing import Any, Iterable

COLS = ("ts", "stream_id", "bitrate_bps", "packets", "cc_errors", "tei_errors", "sync_errors", "rtp_loss",
        "pcr_interval_max_ms", "loss_ts_packets", "socket_drops", "df_ms", "mlr_pps", "pcr_oj_ms", "sample_interval_s")

DEFAULT_INPUTS = [
    {"id": "sports1", "name": "SPORTS1", "url": "udp://239.1.1.1:5000", "rate": 8e6},
    {"id": "hbo", "name": "HBO", "url": "udp://239.1.1.2:5000", "rate": 6e6},
    {"id": "tsn", "name": "TSN", "url": "udp://239.1.1.3:5000", "rate": 5e6},
    {"id": "sports2", "name": "SPORTS2", "url": "udp://239.1.1.4:5000", "rate": 7e6},
    {"id": "hallmark", "name": "Hallmark SRT", "url": "srt://192.0.2.10:9000?mode=caller", "rate": 4e6},
    {"id": "sports1-vvc", "name": "SPORTS1-VVC", "url": "srt://192.0.2.11:9000?mode=caller", "rate": 3e6},
    {"id": "rist-test", "name": "RIST-TEST", "url": "rist://192.0.2.12:9000", "rate": 2.5e6},
    {"id": "euronews", "name": "Euronews", "url": "udp://239.1.1.5:5000", "rate": 4.5e6},
]


def plan(start: float, days: float, inputs: list[dict[str, Any]], seed: int = 7) -> dict[str, Any]:
    """Outages per input, common-cause incidents and monitor gaps, deterministic for a seed."""
    rnd = random.Random(seed)
    end = start + days * 86400
    outages: dict[str, list[tuple[float, float]]] = {i["id"]: [] for i in inputs}
    udp = [i["id"] for i in inputs if i["url"].startswith("udp")]
    # one common-cause outage of every UDP input per 2 days (like the lab's 14 h event, shorter here)
    t = start + 0.6 * 86400
    while t < end - 3600:
        for sid in udp:
            outages[sid].append((t + rnd.uniform(0, 20), t + 1800 + rnd.uniform(0, 30)))
        t += 2 * 86400
    for i in inputs:
        for _ in range(int(days * 3)):
            a = rnd.uniform(start + 600, end - 3600)
            outages[i["id"]].append((a, a + rnd.choice([3, 6, 12, 25, 90, 400])))  # glitches and outages
        # flapping: 4 runs of 4 s separated by 2 s of signal (merged into one outage)
        a = rnd.uniform(start + 3600, end - 7200)
        for k in range(4):
            outages[i["id"]].append((a + 6 * k, a + 6 * k + 4))
    gaps = []
    t = start + 1.3 * 86400
    while t < end - 600:
        gaps.append((t, t + rnd.choice([34, 120, 600])))  # monitor restarts
        t += 1.7 * 86400
    return {"start": start, "end": end, "outages": {k: sorted(v) for k, v in outages.items()}, "gaps": gaps}


def _inside(t: float, spans: list[tuple[float, float]]) -> bool:
    for a, b in spans:
        if a <= t < b:
            return True
        if a > t:
            return False
    return False


def rows(spec: dict[str, Any], inp: dict[str, Any], seed: int = 1) -> Iterable[tuple]:
    rnd = random.Random(zlib.crc32(inp["id"].encode()) + seed)
    t, end = spec["start"], spec["end"]
    outs, gaps = spec["outages"][inp["id"]], spec["gaps"]
    cc = tei = packets = 0
    oi = gi = 0
    while t < end:
        while gi < len(gaps) and gaps[gi][1] <= t:
            gi += 1
        if gi < len(gaps) and gaps[gi][0] <= t:
            t = gaps[gi][1]
            cc = tei = 0  # receivers restarted with the monitor
            continue
        while oi < len(outs) and outs[oi][1] <= t:
            oi += 1
        down = oi < len(outs) and outs[oi][0] <= t
        rate = 0.0 if down else inp["rate"] * rnd.uniform(0.97, 1.03)
        loss = 0
        if not down and rnd.random() < 0.0005:
            cc += rnd.randint(1, 5)
            loss = rnd.randint(1, 20)
        if not down and rnd.random() < 0.0001:
            tei += 1
        packets += int(rate / 1504)
        yield (t + rnd.uniform(-0.02, 0.02), inp["id"], rate, packets, cc, tei, 0, 0, 30.0, loss, 0,
               rnd.uniform(1, 8) if not down else None, float(loss), rnd.uniform(0.1, 2.0) if not down else None, 1.0)
        t += 1.0


def generate(db_path: str | Path, start: float, days: float, inputs: list[dict[str, Any]] | None = None,
             seed: int = 7) -> dict[str, Any]:
    """Create the database with the real schema, then insert the history. Returns the plan (outages, gaps)."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
    from streamscope.store import Store

    inputs = inputs or DEFAULT_INPUTS
    Store(db_path).db.close()
    spec = plan(start, days, inputs, seed)
    db = sqlite3.connect(db_path)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=OFF")
    sql = f"INSERT INTO metrics({','.join(COLS)}) VALUES({','.join('?' * len(COLS))})"
    total = 0
    for inp in inputs:
        batch = []
        for row in rows(spec, inp, seed):
            batch.append(row)
            if len(batch) >= 50000:
                db.executemany(sql, batch)
                total += len(batch)
                batch = []
        db.executemany(sql, batch)
        total += len(batch)
        db.commit()
        rnd = random.Random(seed + len(inp["id"]))
        alarms = []
        for a, b in spec["outages"][inp["id"]]:
            if b - a >= 3:
                t = a + 2.5
                while t < b:
                    alarms.append((t, inp["id"], 1, "NO_SIGNAL", "No input packets for more than 2.5 seconds", None, None))
                    t += 10
            if inp["url"].startswith("srt") and b - a >= 10:
                alarms.append((a + 1, inp["id"], 1, "INPUT_RECONNECT", "SRT input lost (timeout); reconnecting", None, None))
        t = spec["start"]
        while t < spec["end"]:
            if rnd.random() < 0.3:
                alarms.append((t, inp["id"], 1, "CC_ERROR", "Continuity counter discontinuity (3 new)", 256, 3))
            if rnd.random() < 0.6:
                alarms.append((t + 5, inp["id"], 2, "PTS_ERROR", "PTS interval above 700 ms (1 new)", 257, 1))
            if rnd.random() < 0.1:
                alarms.append((t + 9, inp["id"], 3, "PCR_JITTER", "PCR overall jitter 12 ms", 256, 12))
            t += 1800
        db.executemany("INSERT INTO alarms(ts,stream_id,priority,code,message,pid,value) VALUES(?,?,?,?,?,?,?)", alarms)
        if inp["url"].startswith("srt") or inp["url"].startswith("rist"):
            srt = []
            t = spec["start"] - spec["start"] % 60
            while t < spec["end"]:
                if not _inside(t, spec["outages"][inp["id"]]) and not _inside(t, spec["gaps"]):
                    srt.append((t, inp["id"], 60, rnd.uniform(20, 40) * 60, 60, rnd.uniform(15, 20), rnd.uniform(40, 60),
                                120 * 60, 120 * 60, 4 * 60, int(inp["rate"] / 1316 * 60), rnd.randint(0, 30),
                                rnd.randint(0, 1), rnd.randint(0, 30), rnd.randint(0, 3)))
                t += 60
            db.executemany("INSERT OR IGNORE INTO srt_metrics VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", srt)
        if inp["id"] in ("hallmark", "sports1"):
            scte = []
            t = spec["start"] + 300
            while t < spec["end"]:
                scte.append((t, inp["id"], "splice_insert", rnd.randint(1, 9999), None, "{}"))
                scte.append((t + 120, inp["id"], "time_signal", rnd.randint(1, 9999), None, "{}"))
                t += 3600
            db.executemany("INSERT INTO scte35(ts,stream_id,command,event_id,pts_time,data) VALUES(?,?,?,?,?,?)", scte)
        db.commit()
    host = []
    t = spec["start"]
    rnd = random.Random(seed)
    while t < spec["end"]:
        if not _inside(t, spec["gaps"]):
            host.append((t, rnd.uniform(5, 40), rnd.uniform(1, 10), rnd.uniform(20, 35), rnd.uniform(1, 3), 0.0, 1.0))
        t += 30
    db.executemany("INSERT INTO host_metrics(ts,cpu,app_cpu,memory,app_memory,swap,load1) VALUES(?,?,?,?,?,?,?)", host)
    events = []
    for a, b in spec["gaps"]:
        events.append((a, "info", "service", "SERVICE_STOP", "StreamInsight stopped"))
        events.append((b, "info", "service", "SERVICE_START", "StreamInsight started"))
    db.executemany("INSERT INTO events(ts,severity,source,code,message) VALUES(?,?,?,?,?)", events)
    db.commit()
    db.close()
    spec["rows"] = total
    return spec


def config_streams(inputs: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Input definitions for config.json: disabled (no receiver starts), documentation addresses only."""
    return [{"id": i["id"], "name": i["name"], "url": i["url"], "enabled": False, "expected_bitrate_bps": i["rate"],
             "bitrate_tolerance_percent": 15.0, "capture_seconds": 60} for i in (inputs or DEFAULT_INPUTS)]


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("db")
    ap.add_argument("--days", type=float, default=5)
    ap.add_argument("--inputs", type=int, default=len(DEFAULT_INPUTS))
    ap.add_argument("--end", type=float, default=0, help="end of the history (epoch); default: now rounded to the minute")
    args = ap.parse_args()
    end = args.end or (time.time() // 60) * 60
    started = time.time()
    out = generate(args.db, end - args.days * 86400, args.days, DEFAULT_INPUTS[: args.inputs])
    print(f"{out['rows']:,} metric rows in {time.time() - started:.1f} s; gaps {len(out['gaps'])}")
