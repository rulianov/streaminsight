"""SQL-L: dump scte35 rows of a closed window from legacy-core's SQLite (file:...?mode=ro, PVC mounted readOnly). Output JSON on stdout.
    s_dump.py <since> <until>     rows [id, ts, stream_id, command, event_id, pts_time, data]
    s_dump.py version             sqlite version, journal mode, max id, row count"""
import json
import sqlite3
import sys

c = sqlite3.connect("file:/var/lib/streamscope/streamscope.db?mode=ro", uri=True, timeout=5)
c.execute("PRAGMA query_only=1")
if sys.argv[1] == "version":
    print(json.dumps({"sqlite": sqlite3.sqlite_version, "journal_mode": c.execute("PRAGMA journal_mode").fetchone()[0],
                      "max_id": c.execute("SELECT max(id) FROM scte35").fetchone()[0], "rows": c.execute("SELECT count(*) FROM scte35").fetchone()[0]}))
    sys.exit(0)
S, U = float(sys.argv[1]), float(sys.argv[2])
rows = c.execute("SELECT id, ts, stream_id, command, event_id, pts_time, data FROM scte35 WHERE ts BETWEEN ? AND ? ORDER BY id", (S, U)).fetchall()
print(json.dumps(rows, separators=(",", ":")))
