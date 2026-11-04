"""G9 scale on the scratch PRIMARY registry (base argv[1]): 1,000 synthetic rows imported and applied (~2,000 objects if all had passphrases; here 1,000 CRs), export / list latency,
informer = kubectl. 'edit' phase: one edit among 1,000 CRs."""
import io, json, sys, time
sys.path.insert(0, "/work")
from lib11 import *
from streamscope import spreadsheets
base = sys.argv[1]; n = int(sys.argv[2]) if len(sys.argv) > 2 else 1000
XL = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
rows = [{"id": f"si11-s{i:04d}", "name": f"scale {i}", "url": f"srt://192.0.2.{1 + i % 250}:{9000 + i % 1000}", "enabled": False, "expected_bitrate_bps": 2_000_000 + i, "capture_seconds": 60} for i in range(n)]
from streamscope.monitor import StreamConfig
from dataclasses import asdict
book = spreadsheets.write_inputs([asdict(StreamConfig(**r)) for r in rows], "xlsx")
info(f"  workbook {len(book)} bytes, {n} rows")
t0 = time.time(); pv = req(base, "POST", "/api/inputs/import", book, ctype=XL, timeout=300); t_prev = time.time() - t0
j = pv.json()
check(f"preview of {n} rows: {len(j['changes'])} add, 0 errors, {t_prev:.1f} s", pv.status == 200 and len(j["changes"]) == n and not j["errors"], f"{pv.status} {pv.text()[:100]}")
t0 = time.time(); ap = req(base, "POST", "/api/inputs/apply", {"rows": j["rows"], "revision": j["revision"], "confirmation": "IMPORT"}, timeout=600); t_apply = time.time() - t0
check(f"apply of {n} rows: applied in {t_apply:.1f} s (gate <= 120 s)", ap.status == 200 and ap.json().get("applied") is True and t_apply <= 120, f"{ap.status} {ap.text()[:120]} {t_apply:.1f}")
open("/work/scale-apply-s.txt", "w").write(f"{t_apply:.1f}")
exp = []
for _ in range(20):
    r = req(base, "GET", "/api/inputs/export?format=xlsx"); exp.append(r.ms)
check(f"export xlsx p95 {pct(exp, 95):.0f} ms (gate <= 2000 ms) for {n} rows", r.status == 200 and pct(exp, 95) <= 2000 and len(rows_of(r.body)) == n, f"p95 {pct(exp, 95):.0f}")
lst = []
for _ in range(50):
    r = req(base, "GET", "/v1/sources"); lst.append(r.ms)
check(f"GET /v1/sources p95 {pct(lst, 95):.0f} ms (gate <= 500 ms), {len(r.json()['sources'])} sources", r.status == 200 and pct(lst, 95) <= 500 and len(r.json()["sources"]) == n)
single = []
for i in range(20):
    r = req(base, "POST", "/api/streams", {"id": f"si11-s{i:04d}", "name": f"edited {i}"}); single.append(r.ms)
check(f"single edit among {n} CRs (primary path: list, lease, diff, one SSA) p95 {pct(single, 95):.0f} ms", r.status == 201 and pct(single, 95) < 5000)
d = req(base, "GET", "/v1/sources/si11-s0007").json()
check("edited value visible at once (read-your-writes)", d["name"] == "edited 7", d["name"])
t0 = time.time(); pv = req(base, "POST", "/api/inputs/import", book, ctype=XL, timeout=300).json()
info(f"  re-preview of {n} rows after edits: {time.time() - t0:.1f} s, actions {sorted({c['action'] for c in pv['changes']})}")
sys.exit(finish())
