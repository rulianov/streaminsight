"""SQL-L: how many equal-ts alarm rows does the live legacy table hold (tie order risk, read-only)?"""
import json
import sqlite3

c = sqlite3.connect("file:/var/lib/streamscope/streamscope.db?mode=ro", uri=True, timeout=5)
c.execute("PRAGMA query_only=1")
n = c.execute("SELECT count(*) FROM alarms").fetchone()[0]
t = c.execute("SELECT count(*), coalesce(sum(n),0) FROM (SELECT count(*) n FROM alarms GROUP BY ts HAVING count(*)>1)").fetchone()
mix = c.execute("SELECT code, priority, count(*) FROM alarms WHERE ts > strftime('%s','now') - 3600 GROUP BY 1,2 ORDER BY 3 DESC LIMIT 8").fetchall()
print(json.dumps({"rows": n, "tie_ts_values": t[0], "rows_in_ties": t[1], "last_hour_mix": mix}))
