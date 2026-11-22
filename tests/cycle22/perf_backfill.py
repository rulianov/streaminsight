"""Backfill and report timing on a large synthetic history (cycle 22; run by hand, not part of the unit suite).

    PYTHONPATH=src:tests python3 tests/cycle22/perf_backfill.py WORKDIR --inputs 16 --days 10

Generates the history (skipped when WORKDIR/streamscope.db exists), then runs the real `Rollup` thread with its default
pacing (one input-hour per step, 50 ms pause) while a writer thread stores 16 samples per second through `Store.metric`
(the telemetry path) and records how long each insert waited for the store lock. Prints rows/s, wall time, the
extrapolation to the lab's 35.7 M rows, the worst insert wait, and report times."""
from __future__ import annotations

import argparse
import statistics
import threading
import time
from pathlib import Path

from cycle22 import helpers, synth
from streamscope.reporting.rollup import Rollup


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("work")
    ap.add_argument("--inputs", type=int, default=16)
    ap.add_argument("--days", type=float, default=10)
    args = ap.parse_args()
    work = Path(args.work)
    work.mkdir(parents=True, exist_ok=True)
    base = synth.DEFAULT_INPUTS
    inputs = [{**base[i % len(base)], "id": f"{base[i % len(base)]['id']}-{i}", "name": f"{base[i % len(base)]['name']} {i}"}
              for i in range(args.inputs)]
    end = (time.time() // 60) * 60
    db = work / "streamscope.db"
    if not db.exists():
        t = time.time()
        spec = synth.generate(db, end - args.days * 86400, args.days, inputs)
        print(f"generated {spec['rows']:,} rows in {time.time() - t:.0f} s")
    m, svc = helpers.service(work, synth.config_streams(inputs))
    with m.store._reading() as rdb:
        rows = rdb.execute("SELECT COUNT(*) FROM metrics").fetchone()[0]
    waits: list[float] = []
    stop = threading.Event()

    def writer() -> None:
        while not stop.is_set():
            for i in inputs:
                t = time.perf_counter()
                m.store.metric(i["id"] + "-live", {"sampled_at": time.time(), "bitrate_bps": 1e6, "packets": 1, "cc_errors": 0,
                                                   "tei_errors": 0, "sync_errors": 0, "rtp_loss": 0, "pcr_interval_max_ms": 0})
                waits.append(time.perf_counter() - t)
            stop.wait(1.0)

    ru = Rollup(m.store, svc._configured)
    threading.Thread(target=writer, daemon=True).start()
    t = time.time()
    ru.start()
    while not ru.backfill["done"]:
        time.sleep(1)
    wall = time.time() - t
    stop.set()
    ru.stop()
    b = ru.backfill
    print(f"backfill: {rows:,} rows, wall {wall:.0f} s (paced), compute {b['seconds']:.0f} s, {b['rate']:,.0f} rows/s while working")
    print(f"extrapolated to 35.7 M rows: wall {wall * 35.7e6 / rows / 60:.1f} min, CPU {35.7e6 / b['rate'] / 60:.1f} min")
    print(f"telemetry insert during backfill: n={len(waits)}, median {statistics.median(waits) * 1000:.2f} ms, "
          f"p99 {sorted(waits)[int(len(waits) * 0.99)] * 1000:.2f} ms, max {max(waits) * 1000:.1f} ms")
    for preset in ("last_24h", "last_7d", "last_30d"):
        d = svc.normalise_definition({"name": preset, "range": {"preset": preset}})
        t = time.time()
        rep = svc.report(d)
        print(f"report {preset}: {time.time() - t:.2f} s, {len(rep['inputs'])} inputs, {len(rep['outages'])} outages")


if __name__ == "__main__":
    main()
