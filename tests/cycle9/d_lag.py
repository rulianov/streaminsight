"""Gate G9 evaluation (run in si9-drv): lag = applied_at - ts from the writer's histogram metrics_writer_lag_seconds.
    d_lag.py <writer host:port> [--p99 5 --max 5] [--expect-rows N --schema S --prefix synth-]
p99 is the upper bound of the histogram bucket that holds the 99th percentile (buckets 0.05 .. 120 s), so 'p99 <= 5' is exact for the threshold."""
import sys

from lib9 import check, finish, hist_quantile, http_req, pg, prom


def main():
    target = sys.argv[1]
    kv = dict(zip(sys.argv[2::2], sys.argv[3::2]))
    h, p = target.split(":")
    txt = http_req((h, int(p)), "/metrics")[2].decode()
    name = "metrics_writer_lag_seconds"
    count, mx = prom(txt, name + "_count"), prom(txt, name + "_max")
    p99 = hist_quantile(txt, name, 0.99)
    print(f"  lag rows {count}, p50 <= {hist_quantile(txt, name, 0.5)}, p99 <= {p99}, max {mx}")
    check(count and count > 0, "the writer recorded lag samples")
    check(p99 <= float(kv.get("--p99", 5)), f"lag p99 <= {kv.get('--p99', 5)} s")
    check((mx or 0) <= float(kv.get("--max", 5)), f"lag max <= {kv.get('--max', 5)} s", f"max={mx}")
    rejected = prom(txt, "metrics_writer_rows_rejected_total") or 0
    check(rejected == 0, "0 rejected rows", str(rejected))
    if "--expect-rows" in kv:
        c = pg(kv.get("--schema", "public"))
        n = c.execute("SELECT count(*) FROM samples_1s s JOIN sources o USING (source_key) WHERE o.source_id LIKE %s", (kv.get("--prefix", "synth-") + "%",)).fetchone()[0]
        check(n == int(kv["--expect-rows"]), f"{kv['--expect-rows']} rows stored, none lost", f"stored {n}")
    finish()


main()
