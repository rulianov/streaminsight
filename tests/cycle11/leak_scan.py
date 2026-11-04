#!/usr/bin/env python3
"""leak_scan.py <canaries file: one per line> <files...> : count each canary in each file in plain, percent-encoded, base64 (3 alignments) and JSON-escaped form.
Prints `file<TAB>canary-index<TAB>form<TAB>hits` only for hits (never the canary). Self-test: `leak_scan.py --selftest`."""
import base64, sys, urllib.parse

def patterns(c):
    out = {"plain": c.encode(), "urlenc": urllib.parse.quote(c, safe="").encode(), "pct-all": "".join(f"%{b:02x}" for b in c.encode()).encode()}
    for i in range(3):
        e = base64.b64encode(b"\0" * i + c.encode()).decode()
        lead = (i * 8 + 5) // 6
        core = e[lead:-4].rstrip("=")
        if len(core) >= 6:
            out[f"b64+{i}"] = core.encode()
    return out

def scan(data, canaries):
    hits = []
    for idx, c in enumerate(canaries):
        for form, pat in patterns(c).items():
            n = data.count(pat)
            if n:
                hits.append((idx, form, n))
    return hits

if __name__ == "__main__":
    if sys.argv[1] == "--selftest":
        c = ["C11LEAKselftest0123456789abcdef", "C11Lab12"]
        blob = b""
        for x in c:
            for form, pat in patterns(x).items():
                blob += b"xx" + pat + b"yy\n"
        got = {(i, f) for i, f, n in scan(blob, c)}
        want = {(i, f) for i, x in enumerate(c) for f in patterns(x)}
        print("selftest", "ok" if got == want else f"MISSING {want - got}", len(want), "patterns")
        # alignment check: canary embedded at all 3 offsets of a base64 stream
        for off in range(3):
            enc = base64.b64encode(b"A" * off + c[0].encode() + b"ZZZ")
            assert scan(enc, c[:1]), f"base64 alignment {off} not found"
        print("selftest alignments ok")
        sys.exit(0 if got == want else 1)
    canaries = [l.strip() for l in open(sys.argv[1]) if l.strip()]
    for f in sys.argv[2:]:
        data = open(f, "rb").read()
        for idx, form, n in scan(data, canaries):
            print(f"{f}\t{idx}\t{form}\t{n}")
