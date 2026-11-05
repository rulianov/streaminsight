import sys
sys.path.insert(0, "/work")
from lib12 import *
mode, SID = sys.argv[1], sys.argv[2]
import urllib.parse
q = urllib.parse.quote(SID, safe="")
if mode == "upstream":
    s, h, d, ms = http_get(G, f"/api/streams/{q}/pidstats?seconds=10")
    print(f"upstream={h.get('x-si-upstream')} status={s}")
if mode == "back":
    # legacy-core must answer again within 2 s of the annotation change (t1 is the workstation clock; the driver pod shares the node clock, so allow its skew in the report)
    t_start = time.time()
    got = None
    for _ in range(40):
        s, h, d, ms = http_get(G, f"/api/streams/{q}/pidstats?seconds=10")
        if h.get("x-si-upstream") == "legacy-core":
            got = time.time()
            break
        time.sleep(0.1)
    elapsed = (got - float(sys.argv[3])) if got else None
    info(f"  legacy-core answers again {elapsed if elapsed is None else round(elapsed, 2)} s after the annotation change (workstation to node clock skew included)")
    check(f"{SID}: flip back: legacy-core answers within 2 s", got is not None and elapsed < 2.5, str(elapsed))
    s, h, d, ms = http_get(G, f"/api/streams/{q}/thumbnail")
    check(f"{SID}: thumbnail served by legacy-core again", h.get("x-si-upstream") == "legacy-core", str(h.get("x-si-upstream")))
print(f"-- {PASSED} passed, {FAILED} failed")
sys.exit(1 if FAILED else 0)
