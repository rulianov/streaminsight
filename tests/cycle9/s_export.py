"""Run in si9-sqll (legacy-bridge image, PVC readOnly, SQLite mode=ro; short read transactions, one stream at a time).
    s_export.py version                                       -> {"sqlite": ..., "journal_mode": ...}
    s_export.py streams                                       -> JSON list of stream ids in metrics
    s_export.py db <out.db> <stream> <since> <until>          copy the rows of one stream (the three tables) into a scratch SQLite with the SAME DDL
    s_export.py keys <since> <until>                          JSON {table: {stream: {hour: [count, sha256 of the sorted keys]}}} for the exact set comparison of gate G3
    s_export.py restarts <since> <until>                      ts of RECEIVER_RESTART alarms per stream (gate G7a)
Nothing here writes to the legacy file."""
import hashlib
import json
import sqlite3
import sys

DB = "/var/lib/streamscope/streamscope.db"


def ro():
    c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=2, isolation_level=None)
    c.execute("PRAGMA query_only=1")
    return c


def main():
    cmd = sys.argv[1]
    c = ro()
    if cmd == "version":
        print(json.dumps({"sqlite": sqlite3.sqlite_version, "journal_mode": c.execute("PRAGMA journal_mode").fetchone()[0]}))
    elif cmd == "streams":
        print(json.dumps([r[0] for r in c.execute("SELECT DISTINCT stream_id FROM metrics ORDER BY 1")]))
    elif cmd == "db":
        out, stream, since, until = sys.argv[2], sys.argv[3], float(sys.argv[4]), float(sys.argv[5])
        o = sqlite3.connect(out)
        for (sql,) in c.execute("SELECT sql FROM sqlite_master WHERE name IN ('metrics','pid_metrics','srt_metrics','metrics_stream_ts','pid_metrics_stream_ts') AND sql IS NOT NULL"):
            o.execute(sql)
        for table in ("metrics", "pid_metrics", "srt_metrics"):
            n = 0
            c.execute("BEGIN")
            try:
                cur = c.execute(f"SELECT * FROM {table} WHERE stream_id=? AND ts>=? AND ts<=? ORDER BY ts", (stream, since, until))
                while True:
                    rows = cur.fetchmany(5000)
                    if not rows:
                        break
                    o.executemany(f"INSERT INTO {table} VALUES ({','.join('?' * len(rows[0]))})", rows)
                    n += len(rows)
            finally:
                c.execute("COMMIT")
            print(json.dumps({"table": table, "rows": n}))
        o.commit()
    elif cmd == "keys":
        since, until = float(sys.argv[2]), float(sys.argv[3])
        out = {}
        for table, expr in (("metrics", "ts"), ("pid_metrics", "ts||':'||pid"), ("srt_metrics", "ts")):
            res = {}
            for (sid,) in c.execute(f"SELECT DISTINCT stream_id FROM {table}").fetchall():
                c.execute("BEGIN")
                try:
                    rows = c.execute(f"SELECT CAST(ts/3600 AS INTEGER), ts, pid FROM {table} WHERE stream_id=? AND ts>=? AND ts<=?" if table == "pid_metrics"
                                     else f"SELECT CAST(ts/3600 AS INTEGER), ts FROM {table} WHERE stream_id=? AND ts>=? AND ts<=?", (sid, since, until)).fetchall()
                finally:
                    c.execute("COMMIT")
                hours = {}
                for r in rows:
                    hours.setdefault(str(r[0]), []).append(repr(r[1]) if len(r) == 2 else f"{r[1]!r}:{r[2]}")
                res[sid] = {h: [len(v), hashlib.sha256("\n".join(sorted(v)).encode()).hexdigest()] for h, v in hours.items()}
            out[table] = res
        print(json.dumps(out))
    elif cmd == "restarts":
        since, until = float(sys.argv[2]), float(sys.argv[3])
        rows = c.execute("SELECT stream_id, ts FROM alarms WHERE code='RECEIVER_RESTART' AND ts>=? AND ts<=? ORDER BY ts", (since, until)).fetchall()
        print(json.dumps(rows))
    else:
        raise SystemExit("unknown command")


main()
