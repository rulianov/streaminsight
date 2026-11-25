"""Delete only the objects created by the cycle 30 cluster tests: capture files whose title starts with 'c30t' or whose name carries one of the
group ids in <gids file> or whose path is in <paths file>; analyses of those files (single-analysis cleanup, never scope all)."""
import sys
from lib30 import *
gids = [l.strip() for l in open(sys.argv[1]) if l.strip()]
paths = {l.strip() for l in open(sys.argv[2]) if l.strip()}
mine = [f for f in files() if f["path"] in paths or any(g in f["name"] for g in gids) or (f["meta"].get("title") or "").startswith(MARK)]
mp = {f["path"] for f in mine}
for f in mine:
    st, js, _ = call("DELETE", "/api/capture", {"path": f["path"]}); print("delete", f["name"], st)
an = call("GET", "/api/analyses")[1]
for a in an:
    if a["path"] in mp or any(g in a["path"] for g in gids) or a["path"] in paths:
        print("analysis", a["id"], a["path"].split("/")[-1], call("DELETE", "/api/database", {"confirmation": "DELETE", "scope": "analysis", "analysis_id": a["id"]})[:2])
print("remaining files", [f["name"] for f in files()])
print("remaining analyses", [(a["id"], a["path"].split("/")[-1]) for a in call("GET", "/api/analyses")[1]])
