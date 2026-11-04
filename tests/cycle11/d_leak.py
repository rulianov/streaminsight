"""G6 operations through the gateway W (routes ON). d_leak.py ops1|ops2 <C1> <C2> <C3> <C4> <C5> <C6>  (canaries; never printed).
Every response (status line, headers, body; xlsx entries unzipped) is appended to /work/leak-resp.bin for the scan."""
import io, json, sys, time, zipfile
sys.path.insert(0, "/work")
from lib11 import *
from streamscope import spreadsheets
phase = sys.argv[1]; C1, C2, C3, C4, C5, C6 = sys.argv[2:8]
XL = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
OUT = open("/work/leak-resp.bin", "ab")
def rec(label, r):
    OUT.write(f"\n=== {label} {r.status}\n".encode() + "".join(f"{k}: {v}\n" for k, v in r.headers.items()).encode() + b"\n" + r.body + b"\n")
    if r.body[:2] == b"PK":
        try:
            for n in zipfile.ZipFile(io.BytesIO(r.body)).namelist():
                OUT.write(f"--- {n}\n".encode() + zipfile.ZipFile(io.BytesIO(r.body)).read(n) + b"\n")
        except Exception:
            pass
    OUT.flush()
    return r
def call(label, method, path, body=None, **kw):
    return rec(label, req(W, method, path, body, **kw))
if phase == "ops1":
    mk = lambda i, **kw: {"id": f"si11-lk{i}", "name": f"leak {i}", "enabled": False, **kw}
    r = call("create lk1 (SRT, passphrase in body)", "POST", "/api/streams", mk(1, url="srt://192.0.2.51:9000", passphrase=C1, encryption_bits=256))
    check("create lk1: 201, passphrase_set, no canary in answer", r.status == 201 and r.json()["passphrase_set"] and C1 not in r.text(), f"{r.status} {r.text()[:100]}")
    r = call("create lk2 (RIST, 8 chars)", "POST", "/api/streams", mk(2, url="rist://192.0.2.52:8000", passphrase=C2, encryption_bits=128))
    check("create lk2 (RIST): 201", r.status == 201 and r.json()["passphrase_set"], f"{r.status} {r.text()[:100]}")
    r = call("create lk3 (SRT, passphrase only inside the URL)", "POST", "/api/streams", mk(3, url=f"srt://192.0.2.53:9000?passphrase={C3}&pbkeylen=32"))
    check("create lk3 (?passphrase= in URL): 201, url stored without it", r.status == 201 and r.json()["passphrase_set"] and "passphrase=" not in r.json()["url"] and C3 not in r.text(), f"{r.status} {r.text()[:120]}")
    r = call("create lk4 (RIST secret= in URL)", "POST", "/api/streams", mk(4, url=f"rist://192.0.2.54:8000?secret={C4}&aes-type=128"))
    check("create lk4 (?secret= in URL): 201, url stored without it", r.status == 201 and r.json()["passphrase_set"] and "secret=" not in r.json()["url"] and C4 not in r.text(), f"{r.status} {r.text()[:120]}")
    r = call("create with an INVALID passphrase", "POST", "/api/streams", mk(5, url="srt://192.0.2.55:9000", passphrase=C6 + " bad", encryption_bits=128))
    check("invalid passphrase: 400 and the error text does not echo it", r.status == 400 and C6 not in r.text(), f"{r.status} {r.text()[:120]}")
    time.sleep(2.5)
    call("edit lk1 without passphrase", "POST", "/api/streams", {"id": "si11-lk1", "name": "leak 1 renamed"})
    r = call("edit lk1 with a new passphrase", "POST", "/api/streams", {"id": "si11-lk1", "passphrase": C5, "encryption_bits": 256})
    check("edit with a new passphrase: 201 passphrase_set", r.status == 201 and r.json()["passphrase_set"], f"{r.status} {r.text()[:100]}")
    call("toggle lk2 (false)", "POST", "/api/streams/si11-lk2/enabled", {"enabled": False})
    time.sleep(2.5)
    for p in ("/v1/sources", "/v1/sources/si11-lk1", "/v1/sources/si11-lk2", "/v1/sources/si11-lk3", "/v1/sources/si11-lk4", "/v1/sources/-/mirror"):
        call("GET " + p, "GET", p)
    xlsx = call("export xlsx", "GET", "/api/inputs/export?format=xlsx"); xls = call("export xls", "GET", "/api/inputs/export?format=xls")
    call("HEAD export", "HEAD", "/api/inputs/export?format=xlsx")
    ids = [r_["id"] for r_ in rows_of(xlsx.body)]
    check("exports list lk1..lk4 (no passphrase column; rows read back)", all(f"si11-lk{i}" in ids for i in (1, 2, 3, 4)))
    # SAFETY: legacy's import-apply rewrites EVERY row of the workbook (also 'unchanged' ones) with the full 16-key dict, which would normalise the stored form of the 13
    # real inputs. The apply therefore carries only the si11-lk rows (the full export is previewed only, which never writes).
    mine = [r_ for r_ in rows_of(xlsx.body) if str(r_["id"]).startswith("si11-lk")]
    call("import preview of the FULL xlsx export (non-mutating)", "POST", "/api/inputs/import", xlsx.body, ctype=XL)
    sheet = spreadsheets.write_inputs(mine, "xlsx")
    pv = call("import preview of the si11-lk rows", "POST", "/api/inputs/import", sheet, ctype=XL)
    j = pv.json(); check("preview: all unchanged, no errors", {c["action"] for c in j["changes"]} == {"unchanged"} and not j["errors"], str({c["action"] for c in j["changes"]}))
    ap = call("apply of the si11-lk rows", "POST", "/api/inputs/apply", {"rows": j["rows"], "revision": j["revision"], "confirmation": "IMPORT"}, timeout=120)
    check("apply: applied", ap.status == 200 and ap.json()["applied"], f"{ap.status} {ap.text()[:100]}")
    call("preview of the xls export", "POST", "/api/inputs/import", xls.body, ctype=XL)
    call("delete history via fan-out (lk1)", "DELETE", "/v1/sources/si11-lk1/history")
    for u in (R, G):
        call("metrics", "GET", "/metrics") if False else rec("metrics " + u, req(u, "GET", "/metrics"))
    rec("mirror (service)", req(R, "GET", "/v1/sources/-/mirror"))
elif phase == "ops2":
    for i in (1, 2, 3, 4, 5):
        call(f"delete lk{i}", "DELETE", f"/api/streams/si11-lk{i}")
    time.sleep(2.5)
    call("GET /v1/sources after delete", "GET", "/v1/sources")
    call("export after delete", "GET", "/api/inputs/export?format=xlsx")
    check("no si11 inputs left in legacy", scratch_ids(L) == [], str(scratch_ids(L)))
sys.exit(finish())
