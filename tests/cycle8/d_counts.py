"""Gate A 10.3 (legacy rows): SQL-L dump (stdin, JSON rows of s_dump.py) vs the legacy-origin rows of the scte35-service database on the closed window [S, U].
    d_counts.py <S> <U> <label> [--schema scscratch]"""
import hashlib
import json
import sys
from collections import Counter

from lib8 import bad, check, finish, ok, pg

S, U, label = float(sys.argv[1]), float(sys.argv[2]), sys.argv[3]
schema = sys.argv[sys.argv.index("--schema") + 1] if "--schema" in sys.argv else "public"
rows = json.load(sys.stdin)
c = pg(schema)
c.execute("SET default_transaction_read_only = on")
prow = c.execute("SELECT id, ts, stream_id, command, event_id, pts_time, data FROM scte35 WHERE origin='legacy' AND ts BETWEEN %s AND %s", (S, U)).fetchall()
print(f"-- d_counts.py {label}: SQL-L {len(rows)} rows, P legacy {len(prow)} rows, window {U - S:.0f} s")
check(len(rows) == len(prow), f"{label}: total rows equal ({len(rows)})", f"L={len(rows)} P={len(prow)}")
if rows:
    check((min(r[1] for r in rows), max(r[1] for r in rows)) == (min(r[1] for r in prow), max(r[1] for r in prow)) if prow else False, f"{label}: min/max ts equal")
gl, gp = Counter((r[2], r[3]) for r in rows), Counter((r[2], r[3]) for r in prow)
check(gl == gp, f"{label}: per-(stream_id, command) counts equal ({len(gl)} groups)", str({k: (gl.get(k), gp.get(k)) for k in set(gl) | set(gp) if gl.get(k) != gp.get(k)})[:300])
check({(r[0], r[1]) for r in rows} == {(r[0], r[1]) for r in prow}, f"{label}: (id, ts) sets equal")
dl = {r[0]: hashlib.sha256(r[6].encode()).hexdigest() for r in rows}
dp = {r[0]: hashlib.sha256(r[6].encode()).hexdigest() for r in prow}
check(dl == dp, f"{label}: sha256(data) equal per id")
cl = {r[0]: (r[3], r[4], r[5]) for r in rows}
cp = {r[0]: (r[3], r[4], r[5]) for r in prow}
check(cl == cp, f"{label}: (command, event_id, pts_time) equal per id")
d = c.execute("SELECT count(*) FROM (SELECT 1 FROM scte35 WHERE origin='legacy' GROUP BY stream_id, ts, data HAVING count(*) > 1) x").fetchone()[0]
check(d == 0, f"{label}: no natural-key duplicates among legacy rows", str(d))
finish()
