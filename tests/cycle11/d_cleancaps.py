"""d_cleancaps.py <since epoch> : delete (through media-catalog, the owner of DELETE /api/capture) the buffer captures and short recordings the cycle 11 tests created on real inputs (names <id>-<ts>-buffer.ts / <id>-<ts>-rec-*.ts newer than <since>)."""
import re, sys
sys.path.insert(0, "/work")
from lib11 import *
MC = "http://media-catalog-api.streaminsight-ingest.svc"
since = float(sys.argv[1])
files = req(MC, "GET", "/api/files").json()["files"]
n = 0
for f in files:
    if f["root"].endswith("/captures") and f["mtime"] >= since and re.search(r"-\d{8}-\d{6}-(buffer|rec-[^/]*)\.ts$", f["name"]) and f["size"] < 5_000_000:
        r = req(MC, "DELETE", "/api/capture", {"path": f["path"]}); n += 1
        info(f"  deleted {f['name']}: {r.status}")
left = [f["name"] for f in req(MC, "GET", "/api/files").json()["files"] if f["mtime"] >= since and f["root"].endswith("/captures")]
check(f"test captures removed ({n} deleted); newer-than-start captures left: {left}", not left)
sys.exit(finish())
