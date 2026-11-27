"""Spike T0(b), connection level, LOCAL ONLY (scratch SQLite in a temp dir; nothing on the cluster or on 192.0.2.159 is touched).

A writer PROCESS runs the legacy write pattern on a WAL database (inserts at ~200/s, WAL auto-checkpoints, periodic deletes of the
max id (rowid reuse), delete of a whole stream, and a clean-all). The bridge's tail + anti-entropy run in this process through
`mode=ro` connections. A dictionary model applies the published messages with the alarm-service semantics. At the end the model must
equal the database. It proves the tail/reset/sync logic under real concurrent WAL writes; it does NOT prove the read-only
*mount* behaviour (-shm/-wal on a read-only PVC), which is the cluster step of T0 (design 8.1, archive/cycles-0-25:docs/cycle7-implementation-notes.md).

    python tests/cycle7/t0_local_wal_stress.py [seconds=20]
"""
from __future__ import annotations

import json
import multiprocessing
import random
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

from legacy_bridge import log as lb_log
from legacy_bridge.config import Config
from legacy_bridge.metrics import Metrics
from legacy_bridge.resync import ResyncQueue, ResyncRequest
from legacy_bridge.state import MemoryState
from legacy_bridge.tables import ALARMS
from legacy_bridge.tailer import Bridge, connect_ro

lb_log.QUIET = True
DDL = """PRAGMA journal_mode=WAL;
CREATE TABLE alarms (id INTEGER PRIMARY KEY, ts REAL NOT NULL, stream_id TEXT NOT NULL, priority INTEGER NOT NULL, code TEXT NOT NULL,
  message TEXT NOT NULL, pid INTEGER, value REAL, acknowledged INTEGER NOT NULL DEFAULT 0);
CREATE INDEX alarms_stream_ts ON alarms(stream_id, ts);
CREATE TABLE metrics (ts REAL, stream_id TEXT, bitrate_bps REAL);"""


def writer(path: str, seconds: float) -> None:
    db = sqlite3.connect(path, timeout=10)
    rng = random.Random(1)
    end, n, next_event = time.time() + seconds, 0, time.time() + 2
    while time.time() < end:
        t = time.time()
        db.execute("INSERT INTO alarms(ts,stream_id,priority,code,message,pid,value) VALUES(?,?,?,?,?,?,?)",
                   (t, rng.choice(["A", "B", "C", "D"]), rng.randrange(1, 4), "NO_SIGNAL", f"m{n}", rng.choice([None, 256]), rng.random()))
        for _ in range(3):
            db.execute("INSERT INTO metrics VALUES(?,?,?)", (t, "A", 1e6))
        db.commit()
        n += 1
        if t > next_event:
            next_event = t + rng.uniform(1.5, 3.0)
            what = rng.choice(["max", "stream", "all", "max"])
            if what == "max":
                db.execute("DELETE FROM alarms WHERE id = (SELECT max(id) FROM alarms)")
            elif what == "stream":
                db.execute("DELETE FROM alarms WHERE stream_id=?", (rng.choice(["A", "B", "C", "D"]),))
            else:
                db.execute("DELETE FROM alarms")
                db.commit()
                db.execute("VACUUM")                      # clean_database() does this too
            db.commit()
        time.sleep(0.005)
    db.close()


class Model:
    """What alarm-service holds, with its semantics: upsert by id with the ts guard; sync replaces a range."""

    def __init__(self) -> None:
        self.rows: dict[int, list] = {}
        self.raised = 0

    def apply(self, subject: str, payload: bytes) -> None:
        env = json.loads(payload)
        d = env["data"]
        if subject.endswith("raised"):
            self.raised += 1
            row = [d["legacy_id"], env["ts"], env["source_id"], d["priority"], d["code"], d["message"], d["pid"], d["value"], 0]
            old = self.rows.get(row[0])
            if old is None or old[1] != row[1]:
                self.rows[row[0]] = row
        else:
            hi = min(d["to_id"], d["upto_id"])
            keep = {r[0] for r in d["rows"]}
            for r in d["rows"]:
                old = self.rows.get(r[0])
                if old is None or old[1] != r[1]:
                    self.rows[r[0]] = [*r[:8], 0]
            for rid in [k for k, v in self.rows.items() if d["from_id"] <= k <= hi and v[1] >= d["floor_ts"] and k not in keep]:
                del self.rows[rid]


class Pipe:
    def __init__(self, model: Model) -> None:
        self.model = model
        self.count = 0

    def publish(self, messages) -> None:
        for m in messages:
            self.model.apply(m.subject, m.payload)
            self.count += 1


def digest_of(model: Model, floor: float) -> tuple[dict[int, tuple[int, int]], int]:
    out: dict[int, tuple[int, int]] = {}
    for rid, row in model.rows.items():
        if row[1] >= floor:
            c, s = out.get(rid // 1024, (0, 0))
            out[rid // 1024] = (c + 1, s + int(row[1] * 1_000_000))
    return out, max(model.rows, default=0)


def main(seconds: float) -> int:
    tmp = Path(tempfile.mkdtemp(prefix="c7-t0-"))
    path = tmp / "streamscope.db"
    db = sqlite3.connect(path)
    db.executescript(DDL)
    db.close()
    model = Model()
    pipe = Pipe(model)
    cfg = Config.from_env({"BRIDGE_DB": str(path), "BRIDGE_VERSION": "t0"})
    bridge = Bridge(cfg, ALARMS, pipe, MemoryState(), ResyncQueue(), Metrics("b_"))
    bridge.run_pass()
    proc = multiprocessing.Process(target=writer, args=(str(path), seconds))
    proc.start()
    errors, passes, slow, last_resync = 0, 0, 0.0, time.time()
    while proc.is_alive():
        started = time.time()
        bridge.run_pass()
        passes += 1
        errors += 1 if bridge.last_error else 0
        slow = max(slow, time.time() - started)
        if time.time() - last_resync > 2.0:
            last_resync = time.time()
            floor = bridge.state.window_start_ts
            digest, upto = digest_of(model, floor)
            bridge.resyncs.put(ResyncRequest(f"r{passes}", floor, upto, 0, digest))
        time.sleep(0.2)
    proc.join()
    for i in range(6):                                  # settle: a few more passes and resyncs after the writer stopped
        bridge.run_pass()
        floor = bridge.state.window_start_ts
        digest, upto = digest_of(model, floor)
        bridge.resyncs.put(ResyncRequest(f"final{i}", floor, upto, 0, digest))
    bridge.run_pass()
    conn = connect_ro(str(path))
    truth = {r[0]: list(r) for r in conn.execute("SELECT id, ts, stream_id, priority, code, message, pid, value, acknowledged FROM alarms WHERE ts >= ?",
                                                 (bridge.state.window_start_ts,)).fetchall()}
    conn.close()
    ok = truth == model.rows
    print(json.dumps({"passes": passes, "pass_errors": errors, "max_pass_s": round(slow, 3), "published": pipe.count, "tail_resets": bridge.tail_resets_total,
                      "sync_messages": bridge.sync_published_total, "db_rows": len(truth), "model_rows": len(model.rows), "converged": ok,
                      "wal_bytes": (path.with_name(path.name + "-wal").stat().st_size if path.with_name(path.name + "-wal").exists() else 0)}))
    return 0 if ok and errors == 0 else 1


if __name__ == "__main__":
    sys.exit(main(float(sys.argv[1]) if len(sys.argv) > 1 else 20.0))
