"""G3: parity of source-registry-api (R, mirror mode) with legacy-core (L) for POST/DELETE /api/streams*, /api/inputs/export|import|apply.
Each case runs on L and on R from the same state (scratch ids si11-*, created disabled, removed after every case). Status, body, Content-Type and
Content-Disposition must be equal. After every successful mutation through R the exports of R and L must read as equal rows. Then the shadow counter.
usage: d_parity.py <R pod ip> [<R pod ip> ...]   (for /metrics of every pod)"""
import io, json, sys, time
sys.path.insert(0, "/work")
from lib11 import *
import openpyxl
from streamscope import spreadsheets

POD_IPS = sys.argv[1:]
m0 = {ip: metrics_of(f"http://{ip}:8080") for ip in POD_IPS}
BASE = {"id": "si11-v", "name": "parity", "url": "srt://192.0.2.10:9000", "enabled": False}
def b(**kw): return {**BASE, **kw}
PP = "ParityPass0123456789abcdefgh"      # 28 chars, valid SRT passphrase; not a leak canary (script 07 has those)

def reset():
    for sid in scratch_ids(L):
        delete_input(sid, L)

def settle():
    """wait until R's cache shows what legacy holds (the follower projects legacy's file within ~1 s); the shadow run uses the cache"""
    def eq():
        try:
            return rows_of(req(R, "GET", "/api/inputs/export?format=xlsx").body) == rows_of(req(L, "GET", "/api/inputs/export?format=xlsx").body)
        except ValueError:
            return False
    if not wait_for(eq, 10, 0.1):
        UNSETTLED.append(1)

UNSETTLED = []
def run_both(method, path, body=None, setup=(), ctype=None, content_length=None, headers=None, **kw):
    """returns (resp_L, resp_R). setup = POST bodies applied through L before each side; R is called only once its cache has caught up."""
    out = []
    for base in (L, R):
        reset()
        for s in setup:
            req(L, "POST", "/api/streams", s)
        if base is R:
            settle()
        out.append(req(base, method, path, body, ctype=ctype, content_length=content_length, headers=headers, **kw))
        if base is R and method in ("POST", "DELETE") and out[-1].status in (200, 201):
            exp_equal("after " + method + " " + path.split("?")[0])
        reset()
    return out[0], out[1]

EXPORT_FAIL = []
def exp_equal(label):
    # the follower projects legacy's file within ~1 s; the registry waits <= 3 s (X-SI-Mirror), so allow a short settle
    for fmt in ("xlsx", "xls"):
        okk = wait_for(lambda: rows_of(req(R, "GET", f"/api/inputs/export?format={fmt}").body) == rows_of(req(L, "GET", f"/api/inputs/export?format={fmt}").body), 6, 0.3)
        if not okk:
            EXPORT_FAIL.append(f"{label} ({fmt})")

groups = {}
def case(group, name, method, path, body=None, expect=None, **kw):
    l, r = run_both(method, path, body, **kw)
    good, why = same(l, r)
    if expect is not None and good:
        good = expect(l)
        why = "expectation on legacy answer failed"
    g = groups.setdefault(group, [0, 0, []])
    g[0 if good else 1] += 1
    if not good:
        g[2].append(f"{name}: {why} (L {l.status} {l.text()[:90]!r} / R {r.status} {r.text()[:90]!r})")
    return l, r

# ---- A. POST /api/streams validation texts (every ValueError of validate_stream / link_settings, plus the type errors) -----------------------
VAL = {
 "bad id": b(id="si11 bad"), "id with dot": b(id="si11.x"), "empty id": b(id=""), "empty name": b(name="  "), "empty url": b(url=" "),
 "bad scheme": b(url="http://192.0.2.10:9000"), "unknown key": b(bogus=1), "two unknown keys": b(zz=1, aa=2),
 "srt bad mode in url": b(url="srt://192.0.2.10:9000?mode=sideways"), "srt bad pbkeylen": b(url="srt://192.0.2.10:9000?pbkeylen=abc"),
 "bad link_mode": b(link_mode="both"), "passphrase not text": b(passphrase=123), "srt passphrase short": b(passphrase="short", encryption_bits=128),
 "srt passphrase chars": b(passphrase="bad passphrase 12345", encryption_bits=128), "srt key length": b(passphrase=PP, encryption_bits=100),
 "bits without passphrase": b(encryption_bits=128), "rist buffer": b(url="rist://192.0.2.10:8000", rist_buffer_ms=10),
 "rist enc 192": b(url="rist://192.0.2.10:8000", passphrase="abcdefgh", encryption_bits=192),
 "rist short pass": b(url="rist://192.0.2.10:8000", passphrase="x" * 129, encryption_bits=128),
 "udp with listener": b(url="udp://239.1.1.1:5000", link_mode="listener"), "udp with passphrase": b(url="udp://239.1.1.1:5000", passphrase=PP),
 "udp with rist buffer": b(url="udp://239.1.1.1:5000", rist_buffer_ms=100),
 "port too high": b(url="srt://192.0.2.10:99999"), "no port": b(url="srt://192.0.2.10"), "udp no port": b(url="udp://239.1.1.1"),
 "listener with name host": b(url="srt://example.invalid:9000", link_mode="listener"), "caller no host": b(url="srt://:9000"),
 "enabled not bool": b(enabled="yes"), "pcr alarm not bool": b(pcr_accuracy_alarm=1),
 "tolerance 0": b(bitrate_tolerance_percent=0), "tolerance 101": b(bitrate_tolerance_percent=101), "df negative": b(df_limit_ms=-1),
 "pcr jitter huge": b(pcr_jitter_limit_ms=2e9), "tolerance text": b(bitrate_tolerance_percent="abc"),
 "bitrate unit": b(expected_bitrate_bps=5000), "capture 5": b(capture_seconds=5), "capture 601": b(capture_seconds=601),
 "srt latency 10": b(srt_latency_ms=10), "srt latency float": b(srt_latency_ms=100.5), "srt latency text": b(srt_latency_ms="x"),
 "name not text": b(name=5), "url not text": b(url=5), "id not text": b(id=5),
 "missing id": {"name": "x", "url": "srt://192.0.2.10:9000"}, "missing name": {"id": "si11-v", "url": "srt://192.0.2.10:9000"},
 "empty object": {}, "array body": [], "null body": "null", "string body": '"x"',
}
NORESP = ("name not text", "url not text", "id not text", "array body")      # legacy's handler raises AttributeError: no response at all
for name, body in VAL.items():
    if name in NORESP:
        reset(); settle()
        l = req(L, "POST", "/api/streams", body); r = req(R, "POST", "/api/streams", body)
        check(f"DIFFERENCE (finding): '{name}': legacy sends NO response (connection dropped, AttributeError in the handler); R answers {r.status} {r.text()[:70]}", l.status == 0 and r.status == 503, f"L {l.status}{l.error} R {r.status}")
        continue
    case("validation texts", name, "POST", "/api/streams", body)
# success shapes and link-setting extraction (no passphrase may come back)
OK = {
 "plain srt caller": b(), "srt listener empty host": b(url="srt://:9099", link_mode="listener"), "srt listener url form": b(url="srt://0.0.0.0:9099?mode=listener"),
 "srt passphrase in url": b(url=f"srt://192.0.2.10:9000?passphrase={PP}&pbkeylen=32"), "srt secret body": b(passphrase=PP, encryption_bits=256),
 "rist secret in url": b(url="rist://192.0.2.10:8000?secret=abcdefgh&aes-type=128"), "rist listener @": b(url="rist://@:8000"),
 "rist buffer": b(url="rist://192.0.2.10:8000", rist_buffer_ms=500), "udp multicast": b(url="udp://239.255.77.1:5000", interface="bond0"),
 "rtp": b(url="rtp://239.255.77.2:5004"), "all limits": b(bitrate_tolerance_percent=5.5, df_limit_ms=20, pcr_jitter_limit_ms=30, expected_bitrate_bps=2000000, capture_seconds=120, srt_latency_ms=200),
 "whole float bitrate": b(expected_bitrate_bps=2000000.0), "name unicode": b(name="café ☕"),
}
for name, body in OK.items():
    l, r = case("create shapes", name, "POST", "/api/streams", body, expect=lambda l: l.status == 201)
    if "passphrase" in l.text().lower().replace("passphrase_set", ""):
        bad(f"passphrase key in the legacy answer for {name}")
# JSON / transport level
case("request level", "invalid json", "POST", "/api/streams", "{not json")
case("request level", "empty body", "POST", "/api/streams", "", content_length=0)
case("request level", "text/plain json", "POST", "/api/streams", json.dumps(b()), ctype="text/plain")
case("request level", "body over 1 MiB", "POST", "/api/streams", b" " * (1 << 20) + b"{}")
case("request level", "enabled path odd", "POST", "/api/streams/", b())
case("request level", "nested path", "POST", "/api/streams/si11-v/x", b())
case("request level", "GET inputs import", "GET", "/api/inputs/import")
case("request level", "GET inputs apply", "GET", "/api/inputs/apply")
case("request level", "export csv", "GET", "/api/inputs/export?format=csv")
case("request level", "export default is xls", "HEAD", "/api/inputs/export")
# edits keep unspecified fields and the card order
two = [b(id="si11-e1", name="one", df_limit_ms=21), b(id="si11-e2", name="two", url="udp://239.255.77.3:5000"), b(id="si11-e3", name="three")]
case("edit", "rename keeps fields", "POST", "/api/streams", {"id": "si11-e1", "name": "renamed"}, setup=two, expect=lambda l: l.status == 201)
case("edit", "edit middle keeps order", "POST", "/api/streams", {"id": "si11-e2", "capture_seconds": 90}, setup=two)
case("edit", "edit with bad field", "POST", "/api/streams", {"id": "si11-e2", "capture_seconds": 1}, setup=two)
case("edit", "passphrase kept on edit", "POST", "/api/streams", {"id": "si11-e4", "name": "edited"}, setup=two + [b(id="si11-e4", passphrase=PP, encryption_bits=256)])
case("edit", "clear passphrase", "POST", "/api/streams", {"id": "si11-e4", "passphrase": "", "encryption_bits": 0}, setup=two + [b(id="si11-e4", passphrase=PP, encryption_bits=256)])
# enabled: only falsy toggles on disabled inputs, plus ONE listener-mode scratch input (binds a local UDP port in legacy-core, no outbound traffic) for the truthy ones
for name, body in {"false": {"enabled": False}, "zero": {"enabled": 0}, "empty string": {"enabled": ""}, "missing key": {}, "null": {"enabled": None}}.items():
    case("enabled", f"{name} on existing", "POST", "/api/streams/si11-e1/enabled", body, setup=two)
case("enabled", "unknown id", "POST", "/api/streams/si11-nope/enabled", {"enabled": False})
case("enabled", "unicode id (legacy 404)", "POST", "/api/streams/si11-café/enabled", {"enabled": False})
case("enabled", "bad json", "POST", "/api/streams/si11-e1/enabled", "{x", setup=two)
case("enabled", "empty body", "POST", "/api/streams/si11-e1/enabled", "", setup=two, content_length=0)
LST = b(id="si11-lst", url="srt://:9099", link_mode="listener")
for name, body in {"true": {"enabled": True}, "truthy string": {"enabled": "yes"}}.items():
    l, r = case("enabled", f"{name} on listener (worker starts, then removed)", "POST", "/api/streams/si11-lst/enabled", body, setup=[LST])
# delete quirks
case("delete", "existing", "DELETE", "/api/streams/si11-e1", setup=two, expect=lambda l: l.json() == {"deleted": True})
case("delete", "unknown -> false", "DELETE", "/api/streams/si11-nope", expect=lambda l: l.json() == {"deleted": False})
case("delete", "?x=1 quirk keeps the input", "DELETE", "/api/streams/si11-e1?x=1", setup=two)
case("delete", "/a/b deletes b", "DELETE", "/api/streams/si11-zz/si11-e2", setup=two)
case("delete", "%-encoded id is not decoded", "DELETE", "/api/streams/si11%2De1", setup=two)
case("delete", "bare collection", "DELETE", "/api/streams", setup=two)
case("delete", "trailing slash", "DELETE", "/api/streams/si11-e1/", setup=two)
# D-cases (documented deviations): L accepts, R refuses with the registry text; nothing may be created through R
mD0 = {ip: metrics_of(f"http://{ip}:8080") for ip in POD_IPS}
D = {"D1 id > 253": (b(id="si11-" + "a" * 260), "stream id is longer than 253 characters"),
     "D2 fractional capture_seconds": (b(capture_seconds=30.5), "capture_seconds must be a whole number"),
     "D2 fractional bitrate": (b(expected_bitrate_bps=1500000.5), "expected_bitrate_bps must be a whole number"),
     "D3 NaN bitrate": ("NAN", "expected_bitrate_bps must be a finite number"),
     "D3b numeric interface": (b(interface=5), "interface must be text")}
for name, (body, text) in D.items():
    if body == "NAN":
        raw = json.dumps(b()).replace("}", ', "expected_bitrate_bps": NaN}')
        body = raw
    reset(); settle()
    r = req(R, "POST", "/api/streams", body)
    sid = "si11-" + "a" * 260 if name.startswith("D1") else "si11-v"
    created = int(delete_input(sid, L).json().get("deleted"))
    reset()
    l = req(L, "POST", "/api/streams", body)
    lcreated = int(delete_input(sid, L).json().get("deleted")); reset()
    check(f"deviation {name}: R answers 400 '{text}' and creates nothing", r.status == 400 and r.json().get("error") == text and created == 0, f"R {r.status} {r.text()[:100]} created={created}")
    info(f"  (legacy for the same body: {l.status}, created {lcreated})")
mD1 = {ip: metrics_of(f"http://{ip}:8080") for ip in POD_IPS}
# ---- B. import / apply ---------------------------------------------------------------------------------------------------------------------
def xlsx_of(rows, headers=None, formula=False):
    wb = openpyxl.Workbook(); ws = wb.active; ws.title = "Inputs"
    cols = headers or ["id", "name", "url", "enabled"]
    ws.append(cols)
    for r_ in rows:
        ws.append([r_.get(c, "") for c in cols])
    if formula:
        ws["B2"] = "=1+1"
    bio = io.BytesIO(); wb.save(bio); return bio.getvalue()
def newrows(n, prefix="si11-i"): return [{"id": f"{prefix}{i}", "name": f"imp {i}", "url": f"srt://192.0.2.{10+i % 200}:9{i:03d}", "enabled": False} for i in range(n)]
XL = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
case("import", "garbage bytes", "POST", "/api/inputs/import", b"not a workbook", ctype=XL)
case("import", "zero length", "POST", "/api/inputs/import", b"", ctype=XL, content_length=0)
case("import", "over 2 MiB (header only, connection closed)", "POST", "/api/inputs/import", None, ctype=XL, content_length=(2 << 20) + 1)
case("import", "formula", "POST", "/api/inputs/import", xlsx_of(newrows(2), formula=True), ctype=XL)
case("import", "unknown header", "POST", "/api/inputs/import", xlsx_of(newrows(1), headers=["id", "name", "url", "bogus"]), ctype=XL)
case("import", "duplicate header", "POST", "/api/inputs/import", xlsx_of(newrows(1), headers=["id", "name", "url", "id"]), ctype=XL)
case("import", "missing required column", "POST", "/api/inputs/import", xlsx_of(newrows(1), headers=["id", "name"]), ctype=XL)
case("import", "row with bad scheme", "POST", "/api/inputs/import", xlsx_of([{"id": "si11-i1", "name": "x", "url": "ftp://x:1", "enabled": False}]), ctype=XL)
case("import", "row with empty name", "POST", "/api/inputs/import", xlsx_of([{"id": "si11-i1", "name": "", "url": "srt://192.0.2.1:9000"}]), ctype=XL)
case("import", "duplicate ids", "POST", "/api/inputs/import", xlsx_of(newrows(1) + newrows(1)), ctype=XL)
case("import", "1001 rows", "POST", "/api/inputs/import", xlsx_of(newrows(1001)), ctype=XL)
case("import", "3 new rows preview", "POST", "/api/inputs/import", xlsx_of(newrows(3)), ctype=XL, expect=lambda l: l.status == 200 and len(l.json()["changes"]) == 3)
case("import", "update + unchanged preview", "POST", "/api/inputs/import", xlsx_of([{"id": "si11-e1", "name": "changed", "url": "srt://192.0.2.10:9000", "enabled": False}, {"id": "si11-e3", "name": "three", "url": "srt://192.0.2.10:9000", "enabled": False}]), ctype=XL, setup=two)
for fmt in ("xlsx", "xls"):
    # the file exported by L itself re-imports as all unchanged on both
    exp = req(L, "GET", f"/api/inputs/export?format={fmt}").body
    l, r = case("import", f"own {fmt} export previews as unchanged", "POST", "/api/inputs/import", exp, ctype=XL)
    try:
        acts = {c["action"] for c in l.json()["changes"]}
        check(f"own {fmt} export: all 13+ rows are 'unchanged'", acts == {"unchanged"}, str(acts))
    except Exception as e:
        bad(f"own {fmt} export preview unparsable {e}")
# busy input: a real input with a running recording cannot be updated -> preview row error (preview only: never applied)
mB0 = {ip: metrics_of(f"http://{ip}:8080") for ip in POD_IPS}
busy_id = "hbo"
st = req(G, "POST", "/api/capture", {"stream_id": busy_id, "mode": "record", "duration_s": 30, "analyze": False, "include_buffer": False})
if st.status == 202:
    time.sleep(1)
    rows = streams_via(L)
    for r_ in rows:
        if r_["id"] == busy_id:
            r_["name"] = str(r_["name"]) + " x"
    pl = req(L, "POST", "/api/inputs/import", spreadsheets.write_inputs(rows, "xlsx"), ctype=XL)
    pr = req(R, "POST", "/api/inputs/import", spreadsheets.write_inputs(rows, "xlsx"), ctype=XL)
    gd, why = same(pl, pr)
    check("busy input (recording on a real input): preview error text equal on L and R", gd, why)
    check("busy input: row error 'stop the recording or disarm the trigger...'", "stop the recording or disarm the trigger before updating this input" in pl.text())
    req(L, "POST", "/api/capture/stop", {"stream_id": busy_id})
    info("  recording stopped")
else:
    bad(f"could not start the recording for the busy-input case: {st.status} {st.text()[:100]}")
# apply
mB1 = {ip: metrics_of(f"http://{ip}:8080") for ip in POD_IPS}
def apply_body(rows, rev, conf="IMPORT"): return {"rows": rows, "revision": rev, "confirmation": conf}
def rev_now(base): return req(base, "POST", "/api/inputs/import", xlsx_of(newrows(1)), ctype=XL).json()["revision"]
case("apply", "no confirmation", "POST", "/api/inputs/apply", apply_body(newrows(1), "x", "no"))
case("apply", "empty rows", "POST", "/api/inputs/apply", apply_body([], "x"))
case("apply", "non-dict rows", "POST", "/api/inputs/apply", apply_body([1, 2], "x"))
case("apply", "1001 rows", "POST", "/api/inputs/apply", apply_body(newrows(1001), "x"))
case("apply", "stale revision", "POST", "/api/inputs/apply", apply_body(newrows(1), "0" * 64))
case("apply", "bad json", "POST", "/api/inputs/apply", "{x")
case("apply", "row error", "POST", "/api/inputs/apply", apply_body([{"id": "si11-i1", "name": "x", "url": "ftp://x:1"}], rev_now(L)))
# successful apply: revision is the hash of legacy's stored list; with identical start state it is identical on both sides
base_rev = rev_now(L)
l, r = case("apply", "success: 3 new rows", "POST", "/api/inputs/apply", apply_body(newrows(3), base_rev), expect=lambda l: l.status == 200 and l.json()["applied"])
l, r = case("apply", "success: update + add on existing", "POST", "/api/inputs/apply",
            apply_body([{"id": "si11-e1", "name": "changed by apply"}, *newrows(2)], rev_now(L)), setup=two)
# ---- C. result ------------------------------------------------------------------------------------------------------------------------------
reset()
for g, (p, f, fails) in groups.items():
    check(f"{g}: {p}/{p + f} cases identical on L and R (status, body, content type)", f == 0, "; ".join(fails[:4]))
    for x in fails[4:8]:
        info("   more: " + x)
check(f"export of R read as equal rows to L after every successful mutation through R ({'all' if not EXPORT_FAIL else len(EXPORT_FAIL)})", not EXPORT_FAIL, "; ".join(EXPORT_FAIL[:5]))
check("no si11 leftovers in legacy", scratch_ids(L) == [], str(scratch_ids(L)))
m1 = {ip: metrics_of(f"http://{ip}:8080") for ip in POD_IPS}
def mm(m): return sum(v for k, v in m.items() if "shadow_mismatch" in k)
total = {ip: mm(m1[ip]) - mm(m0[ip]) for ip in POD_IPS}; dwin = {ip: mm(mD1[ip]) - mm(mD0[ip]) + mm(mB1[ip]) - mm(mB0[ip]) for ip in POD_IPS}
busy_mm = sum(mm(mB1[ip]) - mm(mB0[ip]) for ip in POD_IPS)
check(f"busy-input preview raised {busy_mm:g} shadow mismatch(es): KNOWN false positive (finding F-R2: the mirror-mode shadow has no worker state, legacy's busy-row error is relayed correctly)", busy_mm <= 1, str(busy_mm))
info(f"  shadow mismatches during this run per pod: {total}; inside the D-case and busy-input windows (excluded: D-cases by design, busy-input = F-R2): {dwin}; total counters now {[mm(m1[ip]) for ip in POD_IPS]}")
check("registry_shadow_mismatch_total did not move outside the D-case and busy-input windows on any API pod", all(total[ip] - dwin[ip] == 0 for ip in POD_IPS), json.dumps({"delta": total, "dwin": dwin}))
check("the cache had caught up with legacy before every request (harness settle never timed out)", not UNSETTLED, str(len(UNSETTLED)))
sys.exit(finish())
