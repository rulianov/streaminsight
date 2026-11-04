"""d_loadres.py <name> <label> : tallies /work/<name>.json (written by d_load.py): PASS when there was traffic and 0 non-2xx."""
import json, sys
sys.path.insert(0, "/work")
from lib11 import *
r = json.load(open(f"/work/{sys.argv[1]}.json"))
info(f"  {sys.argv[2]}: {r['total']} requests, p95 ms {r['p95_ms']}, counts {r['counts']}, first errors {r['errors'][:5]}")
check(f"{sys.argv[2]}: traffic flowed ({r['total']} requests)", r["total"] >= 20)
check(f"{sys.argv[2]}: 0 non-2xx / transport errors (got {r['non2xx']})", r["non2xx"] == 0)
sys.exit(finish())
