# Runs in the legacy-core pod (root): removes the files this suite created (names si5-*, and the paths listed in the manifest). argv: CAPS UP PQ MANIFEST [perf-only]
import os, shutil, sys
caps, up, pq, manifest = sys.argv[1:5]; perf_only = len(sys.argv) > 5
n = 0
perf = os.path.join(caps, "si5-perf")
if os.path.isdir(perf):
    from concurrent.futures import ThreadPoolExecutor
    names = os.listdir(perf)
    with ThreadPoolExecutor(32) as ex: list(ex.map(lambda x: os.unlink(os.path.join(perf, x)), names))
    os.rmdir(perf); n += len(names)
if not perf_only:
    for root in (caps, up, pq):
        for dp, dn, fn in os.walk(root):
            for f in fn:
                if "si5-" in f or f.startswith(".si5-"):
                    os.unlink(os.path.join(dp, f)); n += 1
    sub = os.path.join(caps, "sub")
    if os.path.isdir(sub) and not os.listdir(sub): os.rmdir(sub)
    if os.path.exists(manifest):
        for line in open(manifest).read().split("\n"):
            p = line.strip()
            if (p.startswith(caps + "/") or p.startswith(up + "/")) and os.path.lexists(p) and not os.path.isdir(p):
                os.unlink(p); n += 1
        os.unlink(manifest)
print("removed", n, "files")
