"""snapshot save <file> : staging input export (xlsx via L) as parsed rows + the same through R, saved as JSON; compare <file> : equality with the saved one."""
import json, sys
sys.path.insert(0, "/work")
from lib11 import *
mode, path = sys.argv[1], sys.argv[2]
rows = streams_via(L)
if mode == "save":
    json.dump(rows, open(path, "w"), sort_keys=True)
    check(f"saved {len(rows)} rows from legacy export", len(rows) == 13, str(len(rows)))
else:
    before = json.load(open(path))
    check("staging input export equals the BEFORE snapshot (13 originals unchanged, no si11 leftovers)", before == rows,
          f"{len(before)} vs {len(rows)}; ids now {[r['id'] for r in rows if str(r['id']).startswith('si11')]}")
sys.exit(finish())
