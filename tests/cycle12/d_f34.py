import sys
sys.path.insert(0, "/work")
from lib12 import *
which, SID = sys.argv[1], sys.argv[2]
def post(path, body):
    return http_get(G, path, method="POST", body=json.dumps(body).encode(), headers={"Content-Type": "application/json"}, timeout=90)
if which == "ts":
    s, h, d, ms = post("/api/capture", {"stream_id": SID, "analyze": True, "meta": {"title": "c12 F3"}})
    b = json.loads(d) if s == 201 else {}
    check(f"F3 ts-analysis unreachable: capture 201 with analysis_id null in {ms / 1000:.1f} s (<= 4 s)", s == 201 and b.get("analysis_id") is None and ms <= 4000, f"{s} {d[:120]!r} {ms:.0f} ms")
if which == "mc":
    s, h, d, ms = post("/api/capture", {"stream_id": SID, "analyze": False, "meta": {"title": "c12 F4", "reference": "r", "description": "d"}})
    b = json.loads(d) if s == 201 else {}
    check(f"F4 media-catalog unreachable: capture still succeeds (201) in {ms / 1000:.1f} s", s == 201 and b.get("path"), f"{s} {d[:120]!r}")
print(f"-- {PASSED} passed, {FAILED} failed")
sys.exit(1 if FAILED else 0)
