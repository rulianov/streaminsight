#!/usr/bin/env python3
"""Compare the caption artifacts downloaded from legacy-core (dir A) and media-batch (dir B).
usage: compare_captions.py A B   (each holds the exported files; names come from the directory listing)
Byte-identical required for every file except decoder-*.log (ccextractor prints output paths and timings) and captions.zip;
for captions.zip the member names and CRC-32 values (excluding decoder-*.log members) must be equal.
Exit 0 when equal; prints the differences otherwise."""
import sys
import zipfile
from pathlib import Path

a, b = Path(sys.argv[1]), Path(sys.argv[2])
na, nb = sorted(p.name for p in a.iterdir()), sorted(p.name for p in b.iterdir())
problems = []
if na != nb:
    problems.append(f"artifact name sets differ: only legacy {sorted(set(na) - set(nb))}, only media-batch {sorted(set(nb) - set(na))}")
identical = skipped = 0
for name in sorted(set(na) & set(nb)):
    if name.startswith("decoder-") and name.endswith(".log"):
        skipped += 1
    elif name == "captions.zip":
        def members(p):
            with zipfile.ZipFile(p) as z:
                return {i.filename: i.CRC for i in z.infolist() if not (i.filename.startswith("decoder-") and i.filename.endswith(".log"))}
        ma, mb = members(a / name), members(b / name)
        if ma != mb:
            problems.append(f"captions.zip members differ: {sorted(set(ma) ^ set(mb))} / crc {[k for k in ma if k in mb and ma[k] != mb[k]]}")
        else:
            identical += 1
    elif (a / name).read_bytes() != (b / name).read_bytes():
        problems.append(f"{name}: bytes differ ({(a / name).stat().st_size} vs {(b / name).stat().st_size})")
    else:
        identical += 1
print(f"{len(na)} artifacts, {identical} byte-identical (zip: names+CRC), {skipped} decoder logs skipped")
for p in problems:
    print("DIFF:", p)
sys.exit(1 if problems else 0)
