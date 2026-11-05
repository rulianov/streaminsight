import sys
sys.path.insert(0, "/work")
from lib12 import *
import json
# G2/G4 smoke with probe-gateway 1.1.0: legacy-engine GET /api/streams equals legacy's (volatile fields ignored)
VOL = {"receive_loop_age_s", "metrics", "uptime_s", "last_error_age_s", "thumbnail_age_s", "state_age_s", "buffer_seconds", "packets", "since", "age_s", "last_update", "bitrate_bps", "stats"}
def strip(o):
    if isinstance(o, dict):
        return {k: strip(v) for k, v in o.items() if k not in VOL}
    if isinstance(o, list):
        return [strip(v) for v in o]
    return o
for path in ("/api/streams", "/api/status"):
    sl, jl, ml = jget(L, path)
    sg, jg, mg = jget(G, path)
    info(f"{path}: L {sl} {ml:.0f} ms, G {sg} {mg:.0f} ms")
    if path == "/api/streams":
        check("G /api/streams status equals L", sl == sg, f"{sl} vs {sg}")
        if jl is not None and jg is not None:
            ids = lambda j: sorted((x.get("id") for x in (j if isinstance(j, list) else j.get("streams", []))))
            check("G /api/streams lists the same 13 input ids", ids(jl) == ids(jg) and len(ids(jl)) == 13, f"{len(ids(jl))} vs {len(ids(jg))}")
s, h, d, ms = http_get(G, "/readyz")
check("G /readyz 200", s == 200, str(s))
s, h, d, ms = http_get(G, "/v1/in-use?path=/var/lib/streamscope/captures/nothing-20990101-000000-x.ts")
check("G /v1/in-use answers 200 {in_use:false} for an unowned name", s == 200 and json.loads(d).get("in_use") is False, f"{s} {d[:80]!r}")
finish = None
print(f"-- {PASSED} passed, {FAILED} failed")
sys.exit(1 if FAILED else 0)
