"""Gate G3 (ingest parity, run in si9-drv): per table, stream and hour the service's legacy-origin keys must equal the SQLite keys exactly (count and sha256 of the sorted keys),
for ts in [since, until]. Input: the JSON that `s_export.py keys` printed, on stdin.   d_counts.py <since> <until> <label> [schema]"""
import hashlib
import json
import sys

from lib9 import check, finish, pg


def main():
    since, until, label = float(sys.argv[1]), float(sys.argv[2]), sys.argv[3]
    schema = sys.argv[4] if len(sys.argv) > 4 else "public"
    want = json.load(sys.stdin)
    c = pg(schema)
    sources = dict((r[0], r[1]) for r in c.execute("SELECT source_key, source_id FROM sources").fetchall())
    queries = {"metrics": "SELECT source_key, floor(ts/3600)::bigint, ts FROM samples_1s WHERE origin=1 AND ts>=%s AND ts<=%s",
               "pid_metrics": "SELECT source_key, floor(ts/3600)::bigint, ts, pid FROM pid_1m WHERE origin=1 AND ts>=%s AND ts<=%s",
               "srt_metrics": "SELECT source_key, floor(ts/3600)::bigint, ts FROM srt_1m WHERE origin=1 AND ts>=%s AND ts<=%s"}
    for table, sql in queries.items():
        got = {}
        for r in c.execute(sql, (since, until)).fetchall():
            key = repr(r[2]) if len(r) == 3 else f"{r[2]!r}:{r[3]}"
            got.setdefault(sources[r[0]], {}).setdefault(str(r[1]), []).append(key)
        have = {sid: {h: [len(v), hashlib.sha256("\n".join(sorted(v)).encode()).hexdigest()] for h, v in hours.items()} for sid, hours in got.items()}
        w = want.get(table, {})
        diffs = []
        for sid in sorted(set(w) | set(have)):
            for h in sorted(set(w.get(sid, {})) | set(have.get(sid, {}))):
                a, b = w.get(sid, {}).get(h), have.get(sid, {}).get(h)
                if a != b:
                    diffs.append(f"{sid} hour {h}: sqlite {a and a[0]} rows, service {b and b[0]} rows")
        total = sum(v[0] for hours in w.values() for v in hours.values())
        check(not diffs, f"{label}: {table}: per (stream, hour) key sets equal ({total} rows, {len(w)} streams)", "; ".join(diffs[:5]))
    dup = c.execute("SELECT (SELECT count(*) FROM (SELECT 1 FROM samples_1s GROUP BY source_key, ts HAVING count(*) > 1) a)").fetchone()[0]
    check(dup == 0, f"{label}: 0 duplicate (source, ts) in samples_1s")
    finish()


main()
