"""G5 phase A/B against the scratch PRIMARY registry (base = argv[1]); production files in /work/prod.xlsx and /work/prod.xls (read-only exports of 192.0.2.159)."""
import io, json, sys, time
sys.path.insert(0, "/work")
from lib11 import *
from streamscope import spreadsheets
base, phase = sys.argv[1], sys.argv[2]
XL = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
PPS = sys.argv[3] if len(sys.argv) > 3 else "C11LEAKplaceholderSRTnotused0000"
PPR = sys.argv[4] if len(sys.argv) > 4 else "C11RIST1"
def imp(data): return req(base, "POST", "/api/inputs/import", data, ctype=XL)
def apply_(rows, rev): return req(base, "POST", "/api/inputs/apply", {"rows": rows, "revision": rev, "confirmation": "IMPORT"}, timeout=300)
def rvs(): return {s["id"]: s["resource_version"] for s in req(base, "GET", "/v1/sources").json()["sources"]}
if phase == "A":
    px, ps = open("/work/prod.xlsx", "rb").read(), open("/work/prod.xls", "rb").read()
    prod_x, prod_s = rows_of(px), rows_of(ps)
    check(f"production export read: {len(prod_x)} rows (xlsx), {len(prod_s)} rows (xls)", len(prod_x) == len(prod_s) == 13)
    check("production xlsx rows equal production xls rows (cross-format)", prod_x == prod_s)
    r = imp(px); j = r.json()
    acts = sorted({c["action"] for c in j["changes"]})
    check("scratch preview of the production xlsx: 13 add, 0 errors", r.status == 200 and acts == ["add"] and len(j["changes"]) == 13 and j["errors"] == [], f"{r.status} {acts} {len(j['changes'])} {j['errors'][:2]}")
    a = apply_(j["rows"], j["revision"])
    check("apply: applied true", a.status == 200 and a.json().get("applied") is True, f"{a.status} {a.text()[:150]}")
    lst = req(base, "GET", "/v1/sources").json()["sources"]
    check("13 sources after apply, in the production order", [s["id"] for s in lst] == [r_["id"] for r_ in prod_x], str([s["id"] for s in lst])[:150])
    for fmt, prod in (("xlsx", prod_x), ("xls", prod_s)):
        e = req(base, "GET", f"/api/inputs/export?format={fmt}")
        check(f"scratch {fmt} export equals the production file's rows", e.status == 200 and rows_of(e.body) == prod, f"{e.status}")
        open(f"/work/g5-{fmt}.bin", "wb").write(e.body)
    # xls -> import -> xlsx export, and across formats
    rx, rs = rows_of(open("/work/g5-xlsx.bin", "rb").read()), rows_of(open("/work/g5-xls.bin", "rb").read())
    check("exports equal across formats (xls == xlsx)", rx == rs)
    # re-import the exported files: 13 unchanged; apply = no CR resourceVersion change
    before = rvs()
    for fmt in ("xlsx", "xls"):
        j = imp(open(f"/work/g5-{fmt}.bin", "rb").read()).json()
        acts = sorted({c["action"] for c in j["changes"]})
        check(f"re-import of the {fmt} export previews 13 unchanged", acts == ["unchanged"] and len(j["changes"]) == 13 and not j["errors"], f"{acts} {len(j['changes'])}")
        a = apply_(j["rows"], j["revision"])
        check(f"apply of the unchanged {fmt} import: applied, and no CR resourceVersion changed", a.status == 200 and rvs() == before, f"{a.status} {a.text()[:100]}")
    # xls -> import -> xlsx export
    j = imp(open("/work/g5-xls.bin", "rb").read()).json(); apply_(j["rows"], j["revision"])
    e = req(base, "GET", "/api/inputs/export?format=xlsx")
    check("xls -> import -> xlsx export equals production rows", rows_of(e.body) == prod_x)
    # cross-check against STAGING legacy: preview only (non-mutating) differs only in interface
    stg = streams_via(L)
    byid = {r_["id"]: r_ for r_ in stg}
    diff_fields = {}
    for r_ in prod_x:
        s = byid.get(r_["id"])
        if s is None:
            diff_fields[r_["id"]] = ["<missing in staging>"]; continue
        d = sorted(k for k in set(r_) | set(s) if r_.get(k) != s.get(k))
        if d: diff_fields[r_["id"]] = d
    only_if = all(v == ["interface"] for v in diff_fields.values())
    check(f"production vs staging legacy differ only in 'interface' on {len(diff_fields)} inputs", only_if and len(diff_fields) == 6, str(diff_fields)[:200])
    pv = req(L, "POST", "/api/inputs/import", px, ctype=XL).json()
    upd = sorted(c["config"]["id"] for c in pv["changes"] if c["action"] == "update")
    check("staging legacy preview (non-mutating) of the production file: 'update' exactly for those inputs", upd == sorted(diff_fields) and pv["applied"] is False, f"{upd}")
elif phase == "B1":
    # passphrases: add two synthetic inputs
    for body in ({"id": "si11-pp-srt", "name": "pp srt", "url": "srt://192.0.2.31:9000", "enabled": False, "passphrase": PPS, "encryption_bits": 256},
                 {"id": "si11-pp-rist", "name": "pp rist", "url": "rist://192.0.2.32:8000", "enabled": False, "passphrase": PPR, "encryption_bits": 128}):
        r = req(base, "POST", "/api/streams", body)
        check(f"create {body['id']} (primary mode): 201, passphrase_set true, no passphrase in answer", r.status == 201 and r.json().get("passphrase_set") is True and PPS not in r.text() and PPR not in r.text(), f"{r.status} {r.text()[:120]}")
    lst = {s["id"]: s for s in req(base, "GET", "/v1/sources").json()["sources"]}
    check("GET /v1/sources shows passphrase_set for both and no passphrase key", all(lst[i]["passphrase_set"] and "passphrase" not in lst[i] for i in ("si11-pp-srt", "si11-pp-rist")))
    open("/work/g5-before-b.json", "w").write(json.dumps({k: v["resource_version"] for k, v in lst.items()}))
elif phase == "B2":
    for fmt in ("xlsx", "xls"):
        e = req(base, "GET", f"/api/inputs/export?format={fmt}")
        check(f"{fmt} export has no passphrase value", PPS.encode() not in e.body and PPR.encode() not in e.body)
        open(f"/work/g5b-{fmt}.bin", "wb").write(e.body)
        j = imp(e.body).json()
        acts = sorted({c["action"] for c in j["changes"]})
        check(f"re-import of the {fmt} export (with the two passphrase inputs) previews all unchanged", acts == ["unchanged"] and not j["errors"] and PPS not in json.dumps(j) and PPR not in json.dumps(j), str(acts))
        a = apply_(j["rows"], j["revision"])
        check(f"apply of the {fmt} export: applied", a.status == 200 and a.json().get("applied") is True, f"{a.status} {a.text()[:100]}")
    lst2 = {s["id"]: s for s in req(base, "GET", "/v1/sources").json()["sources"]}
    check("passphrase_set stays true after export/import/apply", all(lst2[i]["passphrase_set"] for i in ("si11-pp-srt", "si11-pp-rist")))
    check("CR resourceVersions unchanged by the no-op applies (includes the two passphrase CRs)", {k: v["resource_version"] for k, v in lst2.items()} == json.load(open("/work/g5-before-b.json")))
elif phase == "B3":
    # edit WITHOUT the passphrase keeps it; edit WITH a new one changes the CR revision (generation annotation) but not by a hash
    r = req(base, "POST", "/api/streams", {"id": "si11-pp-srt", "name": "pp srt edited"})
    check("edit without passphrase keeps it (passphrase_set true)", r.status == 201 and r.json()["passphrase_set"] is True, r.text()[:100])
    r = req(base, "POST", "/api/streams", {"id": "si11-pp-rist", "passphrase": "", "encryption_bits": 0})
    check("clearing a passphrase: passphrase_set false", r.status == 201 and r.json()["passphrase_set"] is False, f"{r.status} {r.text()[:120]}")
    r = req(base, "POST", "/api/streams", {"id": "si11-pp-rist", "passphrase": PPR, "encryption_bits": 128})
    check("setting it again: passphrase_set true", r.status == 201 and r.json()["passphrase_set"] is True, f"{r.status} {r.text()[:120]}")
sys.exit(finish())
