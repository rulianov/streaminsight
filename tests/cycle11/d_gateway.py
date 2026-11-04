"""G4: probe-gateway (G) parity with legacy-core (L) for the GET family under /api/streams/{id}/ and the capture family. Pass-through for every
source (all engine=legacy). Live bodies (pidstats, record state) are compared by status + key set; deterministic ones byte-for-byte.
Real-input operations (buffer capture, 30 s recording, trigger arm/disarm) use analyze=false and one input; nothing in config.json changes."""
import json, sys, time
sys.path.insert(0, "/work")
from lib11 import *
REAL = sys.argv[1] if len(sys.argv) > 1 else "hbo"
MC = sys.argv[2] if len(sys.argv) > 2 else "sports1"

def keys(r):
    try:
        j = r.json()
        return (r.status, sorted(j) if isinstance(j, dict) else type(j).__name__)
    except ValueError:
        return (r.status, r.text()[:60])
def cmp_bytes(name, path, method="GET", body=None, **kw):
    l, g = req(L, method, path, body, **kw), req(G, method, path, body, **kw)
    good, why = same(l, g)
    check(f"{method} {name}: G equals L (status, body, content type)", good, why + f" L {l.status} G {g.status}")
    return l, g
def cmp_keys(name, path, method="GET", body=None, **kw):
    l, g = req(L, method, path, body, **kw), req(G, method, path, body, **kw)
    check(f"{method} {name}: G shape equals L ({keys(l)})", keys(l) == keys(g), f"L {keys(l)} G {keys(g)}")
    return l, g

# ---- thumbnails
for sid in (REAL, MC):
    t = None
    for _ in range(12):
        g = req(G, "GET", f"/api/streams/{sid}/thumbnail")
        if g.status == 200 and g.headers.get("content-type") == "image/jpeg":
            t = g; break
        time.sleep(1)
    l = req(L, "GET", f"/api/streams/{sid}/thumbnail")
    check(f"thumbnail {sid}: G answers 200 image/jpeg with JPEG bytes", t is not None and t.body[:2] == b"\xff\xd8", f"{g.status} {g.headers.get('content-type')}")
    if t is not None:
        for h in ("x-thumbnail-age", "x-thumbnail-program", "x-thumbnail-pid", "cache-control"):
            check(f"thumbnail {sid}: header {h} present and equal in kind to L", h in t.headers and h in l.headers, f"G {sorted(t.headers)} L {sorted(l.headers)}")
        check(f"thumbnail {sid}: X-Served-By probe-gateway, upstream legacy-core", t.headers.get("x-served-by") == "probe-gateway" and t.headers.get("x-si-upstream") == "legacy-core", str({k: v for k, v in t.headers.items() if k.startswith("x-")}))
hl, hg = req(L, "HEAD", f"/api/streams/{REAL}/thumbnail"), req(G, "HEAD", f"/api/streams/{REAL}/thumbnail")
check("HEAD thumbnail: same status and content type", (hl.status, hl.headers.get("content-type")) == (hg.status, hg.headers.get("content-type")), f"{hl.status}/{hg.status}")
cmp_bytes("thumbnail unknown id", "/api/streams/si11-nope/thumbnail")
cmp_bytes("thumbnail odd id", "/api/streams/a%20b/thumbnail")
# ---- pidstats
for q in ("", "?seconds=1", "?seconds=99999", "?seconds=60"):
    cmp_keys(f"pidstats {REAL}{q}", f"/api/streams/{REAL}/pidstats{q}")
cmp_bytes("pidstats unknown id", "/api/streams/si11-nope/pidstats")
cmp_bytes("pidstats bad seconds", f"/api/streams/{REAL}/pidstats?seconds=abc")
# ---- history (forwarded to history.url = legacy-core): an old fixed window is deterministic
old = int(time.time()) - 3 * 86400
for what in ("bitrates", "srt", "series"):
    cmp_bytes(f"{what} fixed old window", f"/api/streams/{REAL}/{what}?since={old}&until={old + 600}")
    cmp_keys(f"{what} live window", f"/api/streams/{REAL}/{what}?seconds=60")
    cmp_bytes(f"{what} bad window", f"/api/streams/{REAL}/{what}?since=10&until=5")
    cmp_bytes(f"{what} unknown id", f"/api/streams/si11-nope/{what}?since={old}&until={old + 600}")
# ---- everything else under GET /api/streams is forwarded verbatim
for p in ("/api/streams", "/api/streams/", f"/api/streams/{REAL}", f"/api/streams/{REAL}/nothing", "/api/streamsX"):
    cmp_bytes(f"other {p}", p)
hl, hg = req(L, "HEAD", f"/api/streams/{REAL}/nothing"), req(G, "HEAD", f"/api/streams/{REAL}/nothing")
check("HEAD other: same status", hl.status == hg.status, f"{hl.status}/{hg.status}")
# ---- capture family
cmp_bytes("capture without stream_id", "/api/capture", "POST", {})
cmp_bytes("capture invalid json", "/api/capture", "POST", "{x")
cmp_bytes("capture unknown stream", "/api/capture", "POST", {"stream_id": "si11-nope", "analyze": False})
cmp_bytes("capture record unknown stream", "/api/capture", "POST", {"stream_id": "si11-nope", "mode": "record", "analyze": False})
cmp_bytes("stop without stream_id", "/api/capture/stop", "POST", {})
cmp_bytes("stop unknown stream", "/api/capture/stop", "POST", {"stream_id": "si11-nope"})
cmp_bytes("trigger arm unknown stream", "/api/capture/trigger", "POST", {"stream_id": "si11-nope", "alarm": True})
cmp_bytes("trigger disarm unknown stream", "/api/capture/trigger", "DELETE", {"stream_id": "si11-nope"})
cmp_bytes("trigger arm without condition", "/api/capture/trigger", "POST", {"stream_id": REAL})
cmp_bytes("trigger arm bad priority", "/api/capture/trigger", "POST", {"stream_id": REAL, "alarm": True, "alarm_priority": 9})
for m, p in (("GET", "/api/capture/stop"), ("GET", "/api/capture/trigger"), ("PUT", "/api/capture/trigger"), ("OPTIONS", "/api/capture"), ("PUT", "/api/capture/stop"), ("GET", "/api/capture")):
    cmp_bytes(f"other method {m} {p}", p, m)
# real input: buffer capture, recording, trigger
caps = []
for name, base in (("L", L), ("G", G)):
    r = req(base, "POST", "/api/capture", {"stream_id": REAL, "analyze": False})
    j = r.json() if r.status == 201 else {}
    check(f"buffer capture on {REAL} via {name}: 201 with path, analysis_id null", r.status == 201 and "path" in j and j.get("analysis_id") is None, f"{r.status} {r.text()[:100]}")
    caps.append(j.get("path"))
open("/work/captures.txt", "w").write("\n".join(str(c) for c in caps))
shapes = []
for name, base in (("L", L), ("G", G)):
    r = req(base, "POST", "/api/capture", {"stream_id": REAL, "mode": "record", "duration_s": 30, "analyze": False, "include_buffer": False})
    st = req(base, "POST", "/api/capture/stop", {"stream_id": REAL})
    shapes.append((name, keys(r), st.status))
    check(f"record start via {name}: 202", r.status == 202, f"{r.status} {r.text()[:100]}")
    check(f"record stop via {name}: 200", st.status == 200, f"{st.status} {st.text()[:100]}")
    time.sleep(2)
check("record/stop shapes equal on L and G", shapes[0][1:] == shapes[1][1:], str(shapes))
arm = {"stream_id": REAL, "alarm": True, "alarm_priority": 1, "pre_s": 10, "post_s": 10, "cooldown_s": 300}
tr = []
for name, base in (("L", L), ("G", G)):
    a = req(base, "POST", "/api/capture/trigger", arm)
    d = req(base, "DELETE", "/api/capture/trigger", {"stream_id": REAL})
    tr.append((name, keys(a), keys(d)))
    check(f"trigger arm via {name}: 201, disarm 200", a.status == 201 and d.status == 200, f"{a.status} {d.status} {a.text()[:90]}")
check("trigger shapes equal on L and G", tr[0][1:] == tr[1][1:], str(tr))
def clean():
    st = req(L, "GET", "/api/status").json()
    mine = [s for s in (st.get("streams", st) if isinstance(st, dict) else st) if isinstance(s, dict) and s.get("id") == REAL]
    return bool(mine) and not mine[0].get("recording") and not mine[0].get("trigger")
check(f"{REAL} left clean (within 10 s): no recording, no trigger", wait_for(clean, 10, 0.5))
sys.exit(finish())
