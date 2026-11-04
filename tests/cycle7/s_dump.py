"""SQL-L: dump alarms of a closed window from legacy-core's SQLite (file:...?mode=ro, PVC mounted readOnly). Output JSON lines on stdout.
    s_dump.py <since> <until>   or   s_dump.py version"""
import json
import sqlite3
import sys

if sys.argv[1] == "version":
    c = sqlite3.connect("file:/var/lib/streamscope/streamscope.db?mode=ro", uri=True, timeout=5)
    print(json.dumps({"sqlite": sqlite3.sqlite_version, "journal_mode": c.execute("PRAGMA journal_mode").fetchone()[0],
                      "max_id": c.execute("SELECT max(id) FROM alarms").fetchone()[0], "rows": c.execute("SELECT count(*) FROM alarms").fetchone()[0]}))
    sys.exit(0)
S, U = float(sys.argv[1]), float(sys.argv[2])
c = sqlite3.connect("file:/var/lib/streamscope/streamscope.db?mode=ro", uri=True, timeout=5)
c.execute("PRAGMA query_only=1")
rows = c.execute("SELECT id, ts, stream_id, priority, code, pid FROM alarms WHERE ts BETWEEN ? AND ? ORDER BY id", (S, U)).fetchall()
print(json.dumps(rows, separators=(",", ":")))
