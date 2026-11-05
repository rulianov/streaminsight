"""Gate C: commands through probe-gateway (G, in-cluster; the public route stays OFF) for an engine=probe source. Usage: d_cmds.py <phase> <source id> [real|synth]
phases: basic (thumbnail, pidstats, state, history verbs, capture, record, in-use, error texts), arm (arm the trigger), after (check the triggered recording, disarm),
notrunning (error texts while the input is down), readonly (thumbnail, pidstats, state, bitrate_history, srt_report for a flipped real source).
Files created are named <source id>-<stamp>-*; only those are deleted, through media-catalog (the in-use checker path)."""
import sys
sys.path.insert(0, "/work")
from lib12 import *
import urllib.parse

CAT = "http://media-catalog-api.streaminsight-ingest.svc"
TSA = "http://ts-analysis-api.streaminsight-ingest.svc"
phase, SID = sys.argv[1], sys.argv[2]
kind = sys.argv[3] if len(sys.argv) > 3 else "synth"
q = urllib.parse.quote(SID, safe="")


def post(path, body, base=G, **kw):
    return http_get(base, path, method="POST", body=json.dumps(body).encode(), headers={"Content-Type": "application/json"}, **kw)


def pj(path, args=None):
    s, h, d, ms = post(f"/v1/probe/{q}/{path}", {"args": args or {}})
    try:
        return s, json.loads(d), ms
    except Exception:  # noqa: BLE001
        return s, d, ms


def state():
    s, j, _ = pj("state")
    return j if s == 200 else {}


def cat_delete(path):
    s, h, d, ms = http_get(CAT, "/api/capture", method="DELETE", body=json.dumps({"path": path}).encode(), headers={"Content-Type": "application/json"}, timeout=60)
    try:
        return s, json.loads(d)
    except Exception:  # noqa: BLE001
        return s, d


def thumb():
    for _ in range(25):
        s, h, d, ms = http_get(G, f"/api/streams/{q}/thumbnail")
        if s == 200 and h.get("content-type") == "image/jpeg":
            return s, h, d, ms
        time.sleep(1)
    return s, h, d, ms


if phase == "readonly":
    s, h, d, ms = thumb()
    check(f"{SID}: thumbnail 200 image/jpeg JPEG bytes via the probe", s == 200 and d[:2] == b"\xff\xd8", f"{s} {h.get('content-type')}")
    check(f"{SID}: thumbnail X-SI-Upstream probe, X-Served-By probe-gateway", h.get("x-si-upstream") == "probe" and h.get("x-served-by") == "probe-gateway", str({k: v for k, v in h.items() if k.startswith("x-")}))
    for hh in ("x-thumbnail-age", "x-thumbnail-program", "x-thumbnail-pid"):
        check(f"{SID}: thumbnail header {hh}", hh in h, str(sorted(h)))
    s, j, ms = jget(G, f"/api/streams/{q}/pidstats?seconds=60")
    check(f"{SID}: pidstats 200 JSON", s == 200 and isinstance(j, dict), str(s))
    sl, jl, _ = jget(L, f"/api/streams/{q}/pidstats?seconds=60")
    if sl == 200 and isinstance(jl, dict):
        check(f"{SID}: probe pidstats key set equals legacy's", sorted(j or {}) == sorted(jl), f"{sorted(j or {})} vs {sorted(jl)}")
    for verb in ("state", "bitrate_history", "srt_report"):
        s, j, ms = pj(verb, {"seconds": 60} if verb == "bitrate_history" else {})
        check(f"{SID}: /v1/probe {verb} -> {s} ({ms:.0f} ms)", s == 200 or (verb == "srt_report" and s == 400), str(j)[:100])
    sys.exit(0 if not FAILED else 1)

if phase == "basic":
    st = state()
    check("state: running, shadow flag present", st.get("status") == "running" and st.get("shadow") is True, str({k: st.get(k) for k in ("status", "shadow")}))
    # thumbnail
    s, h, d, ms = thumb()
    check("thumbnail: 200 image/jpeg", s == 200 and d[:2] == b"\xff\xd8", f"{s} {h.get('content-type')}")
    check("thumbnail: X-SI-Upstream probe", h.get("x-si-upstream") == "probe", str({k: v for k, v in h.items() if k.startswith("x-")}))
    check("thumbnail: X-Thumbnail-Age/-Program/-PID headers", all(k in h for k in ("x-thumbnail-age", "x-thumbnail-program", "x-thumbnail-pid")), str(sorted(h)))
    # pidstats
    s, j, ms = jget(G, f"/api/streams/{q}/pidstats?seconds=30")
    check("pidstats 200", s == 200 and isinstance(j, dict) and j, f"{s}")
    # capture, buffer
    t0 = time.time()
    s, h, d, ms = post("/api/capture", {"stream_id": SID, "analyze": True, "meta": {"title": "c12 buffer", "reference": "c12-ref", "description": "cycle 12 gate C"}})
    body = json.loads(d) if s == 201 else {}
    check("buffer capture: 201 {path, analysis_id}", s == 201 and "path" in body and isinstance(body.get("analysis_id"), int), f"{s} {d[:150]!r}")
    cap = body.get("path", "")
    check("capture path is on the legacy absolute layout /var/lib/streamscope/captures/<id>-...", cap.startswith("/var/lib/streamscope/captures/") and os.path.basename(cap).startswith(SID + "-"), cap)
    info(f"  capture answered in {ms:.0f} ms (analysis_id {body.get('analysis_id')})")
    s, h, d, ms = http_get(CAT, f"/v1/files/meta?path={urllib.parse.quote(cap)}")
    meta = json.loads(d) if s == 200 and d else None
    check("catalog metadata: title/reference/description written", meta and meta.get("title") == "c12 buffer" and meta.get("reference") == "c12-ref", str(meta)[:200])
    check("catalog metadata: source text 'Rolling buffer snapshot of input ...' (media-catalog 1.1.0)", meta and str(meta.get("source", "")).startswith("Rolling buffer snapshot of input"), str(meta)[:200])
    s, h, d, ms = http_get(CAT, f"/v1/files/content?path={urllib.parse.quote(cap)}", timeout=60)
    size = len(d)
    exp = 30 * 5_000_000 / 8
    check(f"capture readable through media-catalog, size {size} B vs ~{exp:.0f} B (within 25%)", s == 200 and abs(size - exp) / exp < 0.25, f"{s}")
    check("capture is MPEG-TS (sync bytes every 188 B)", size > 188 * 20 and all(d[i] == 0x47 for i in range(0, 188 * 20, 188)))
    aid = body.get("analysis_id")
    done = None
    for _ in range(40):
        s, j, _ = jget(TSA, f"/api/analysis/{aid}")
        if s == 200 and j and j.get("status") in ("complete", "failed"):
            done = j
            break
        time.sleep(2)
    check("ts-analysis: row for the capture reaches a final state", done is not None, str(j)[:150] if not done else "")
    if done:
        check("ts-analysis: analysis of the probe capture succeeded", done.get("status") in ("complete",), str(done)[:200])
    s, r = cat_delete(cap)
    check("delete of the finished capture through media-catalog -> 200", s == 200 and (r or {}).get("deleted") is True, f"{s} {str(r)[:120]}")
    # record 30 s
    s, h, d, ms = post("/api/capture", {"stream_id": SID, "mode": "record", "duration_s": 30, "analyze": True, "meta": {"title": "c12 record"}})
    rec = json.loads(d) if s == 202 else {}
    check("record start: 202 recording state", s == 202 and rec.get("path") and rec.get("duration_s") == 30, f"{s} {d[:150]!r}")
    rpath = rec.get("path", "")
    s, h, d, ms = post("/api/capture", {"stream_id": SID, "mode": "record", "duration_s": 30})
    check("second record: 400 'a recording is already running on this input'", s == 400 and b"a recording is already running on this input" in d, f"{s} {d[:150]!r}")
    # in-use while recording
    s, r = cat_delete(rpath)
    check("DELETE of the file being recorded -> 400 'stop the active recording before deleting it'", s == 400 and "stop the active recording before deleting it" in json.dumps(r), f"{s} {str(r)[:150]}")
    s, h, d, ms = http_get(G, "/v1/in-use?path=" + urllib.parse.quote(rpath))
    check("probe-gateway /v1/in-use for the recording: in_use true", s == 200 and json.loads(d).get("in_use") is True, f"{s} {d[:120]!r}")
    time.sleep(1)
    s, h, d, ms = post("/api/capture/stop", {"stream_id": SID})
    last = json.loads(d) if s == 200 else {}
    check("record stop: 200 last_recording", s == 200 and (last or {}).get("path") == rpath, f"{s} {d[:200]!r}")
    time.sleep(2)
    s, h, d, ms = http_get(G, "/v1/in-use?path=" + urllib.parse.quote(rpath))
    check("after stop: in_use false", s == 200 and json.loads(d).get("in_use") is False, f"{s} {d[:120]!r}")
    s, h, d, ms = http_get(CAT, f"/v1/files/content?path={urllib.parse.quote(rpath)}", timeout=60)
    check(f"stopped recording readable ({len(d)} B, > 0)", s == 200 and len(d) > 188 * 100, str(s))
    s, h, d, ms = http_get(CAT, f"/v1/files/meta?path={urllib.parse.quote(rpath)}")
    meta = json.loads(d) if s == 200 and d else None
    check("record metadata source 'Live recording of input ...'", meta and str(meta.get("source", "")).startswith("Live recording of input"), str(meta)[:200])
    for _ in range(30):                      # the monolith refuses while the recording's analysis runs: 'wait for the running analysis to finish before deleting this capture'
        s, r = cat_delete(rpath)
        if s != 400 or "analysis" not in json.dumps(r):
            break
        time.sleep(2)
    check("after stop: delete -> 200 deleted", s == 200 and (r or {}).get("deleted") is True, f"{s} {str(r)[:120]}")
    # include_buffer
    s, h, d, ms = post("/api/capture", {"stream_id": SID, "mode": "record", "duration_s": 10, "include_buffer": True, "analyze": False})
    rec = json.loads(d) if s == 202 else {}
    check("record with include_buffer: 202", s == 202, f"{s} {d[:120]!r}")
    time.sleep(13)
    s, j, _ = pj("state")
    lr = (j or {}).get("last_recording") or {}
    s, h, d, ms = http_get(CAT, f"/v1/files/content?path={urllib.parse.quote(rec.get('path', ''))}", timeout=60)
    exp = (10 + 30) * 625000
    check(f"include_buffer recording holds buffer + 10 s: {len(d)} B vs ~{exp} B (within 30%)", s == 200 and abs(len(d) - exp) / exp < 0.30, f"{s}")
    cat_delete(rec.get("path", ""))
    # /v1/probe verbs
    s, j, ms = pj("bitrate_history", {"seconds": 60})
    check("bitrate_history: 200 with samples", s == 200 and isinstance(j, dict) and j.get("samples"), str(j)[:100])
    s, j, ms = pj("srt_report")
    check("srt_report: 200 with tool and connection data", s == 200 and isinstance(j, dict) and j.get("tool"), str(j)[:150])
    s, j, ms = pj("clear_history")
    check("clear_history -> {'deleted': {}}", s == 200 and j == {"deleted": {}}, str(j)[:100])
    s, j, ms = pj("nonsense")
    check("unknown verb -> 404", s == 404, f"{s} {str(j)[:100]}")
    s, h, d, ms = post(f"/v1/probe/{q}/state", {"args": "x"})
    check("bad args -> 4xx", 400 <= s < 500, f"{s} {d[:100]!r}")
    s, h, d, ms = post("/api/capture/trigger", {"stream_id": SID})
    check("trigger without condition -> 400 'choose at least one trigger condition'", s == 400 and b"choose at least one trigger condition" in d, f"{s} {d[:150]!r}")
    s, h, d, ms = post("/api/capture/trigger", {"stream_id": SID, "alarm": True, "pre_s": 999})
    check("trigger pre-roll beyond the buffer -> 400 text of the monolith", s == 400 and b"pre-roll must be between 0 and 30 s" in d, f"{s} {d[:200]!r}")

if phase == "arm":
    s, h, d, ms = post("/api/capture/trigger", {"stream_id": SID, "alarm": True, "alarm_priority": 3, "pre_s": 10, "post_s": 10, "analyze": True, "meta": {"title": "c12 trig"}})
    check("trigger arm: 201", s == 201, f"{s} {d[:200]!r}")
    st = state()
    check("state shows the armed trigger", bool(st.get("trigger")), str(st.get("trigger"))[:120])

if phase == "after":
    time.sleep(1)
    st = state()
    lt, lr = st.get("last_trigger"), st.get("last_recording")
    info(f"  last_trigger={str(lt)[:200]}")
    info(f"  last_recording={str(lr)[:200]}")
    check("a trigger fired", bool(lt), str(st.get("trigger"))[:200])
    # wait for the post-roll to finish
    for _ in range(40):
        st = state()
        if not st.get("recording"):
            break
        time.sleep(1)
    lr = st.get("last_recording") or {}
    path = lr.get("path", "")
    check("triggered recording finished and has a path", bool(path), str(lr)[:200])
    if path:
        s, h, d, ms = http_get(CAT, f"/v1/files/meta?path={urllib.parse.quote(path)}")
        meta = json.loads(d) if s == 200 and d else None
        check("triggered recording metadata: title from meta, source 'Triggered capture (<reason>) of input <label>' (legacy puts the text in `source`)", meta and meta.get("title") == "c12 trig" and str(meta.get("source", "")).startswith("Triggered capture (") and " of input " in str(meta.get("source", "")), str(meta)[:300])
        s, h, d, ms = http_get(CAT, f"/v1/files/content?path={urllib.parse.quote(path)}", timeout=60)
        exp = 10 * 625000
        check(f"triggered recording holds at least the 10 s post-roll: {len(d)} B vs >= {int(exp * 0.8)} B (the pre-roll is whatever the ring held after the generator restart)", s == 200 and len(d) >= exp * 0.8, f"{s}")
        cat_delete(path)
    s, h, d, ms = http_get(G, f"/api/capture/trigger", method="DELETE", body=json.dumps({"stream_id": SID}).encode(), headers={"Content-Type": "application/json"})
    check("trigger disarm: 200 {'trigger': ...}", s == 200 and "trigger" in json.loads(d), f"{s} {d[:120]!r}")

if phase == "notrunning":
    s, h, d, ms = post("/api/capture", {"stream_id": SID, "analyze": False})
    info(f"  capture while input down: {s} {d[:160]!r}")
    check("capture while reconnecting: 201 from the ring (the legacy code keeps the ring across a reconnect)", s == 201, f"{s} {d[:150]!r}")
    if s == 201:
        cat_delete(json.loads(d)["path"])
    s, h, d, ms = post("/api/capture/trigger", {"stream_id": SID, "alarm": True})
    check("trigger arm while down: 400 'input is not running'", s == 400 and b"input is not running" in d, f"{s} {d[:150]!r}")
    s, h, d, ms = post("/api/capture", {"stream_id": SID, "mode": "record", "duration_s": 5})
    info(f"  record while down: {s} {d[:160]!r}")
    check("record while down: 400 'input is not running'", s == 400 and b"input is not running" in d, f"{s} {d[:150]!r}")

if phase == "realcap":
    # buffer capture on a flipped REAL source: analyze=false, then delete our own file again
    sl, jl, _ = jget(L, "/api/status")
    cs = next((x["capture_seconds"] for x in jl["streams"] if x["id"] == SID), 60)
    br = next((x["metrics"]["bitrate_bps"] for x in jl["streams"] if x["id"] == SID), 1e7)
    s, h, d, ms = post("/api/capture", {"stream_id": SID, "analyze": False, "meta": {"title": "c12 real", "reference": "c12", "description": "cycle 12 flip test"}})
    body = json.loads(d) if s == 201 else {}
    check(f"{SID}: buffer capture via the probe: 201 with analysis_id null ({ms:.0f} ms)", s == 201 and body.get("analysis_id") is None and body.get("path"), f"{s} {d[:150]!r}")
    cap = body.get("path", "")
    s, h, d, ms = http_get(CAT, f"/v1/files/content?path={urllib.parse.quote(cap)}", timeout=120)
    exp = cs * br / 8
    check(f"{SID}: capture size {len(d)} B vs ~{exp:.0f} B ({cs} s at {br / 1e6:.1f} Mb/s, within 25%)", s == 200 and abs(len(d) - exp) / exp < 0.25, str(s))
    check(f"{SID}: capture is MPEG-TS", len(d) > 188 * 20 and all(d[i] == 0x47 for i in range(0, 188 * 20, 188)))
    s, h, d, ms = http_get(CAT, f"/v1/files/meta?path={urllib.parse.quote(cap)}")
    meta = json.loads(d) if s == 200 and d else None
    check(f"{SID}: metadata source 'Rolling buffer snapshot of input ...'", meta and str(meta.get("source", "")).startswith("Rolling buffer snapshot of input"), str(meta)[:160])
    s, r = cat_delete(cap)
    check(f"{SID}: own capture file deleted again", s == 200, f"{s} {str(r)[:100]}")

if phase == "cleanup":
    s, h, d, ms = http_get(CAT, "/v1/files?root=captures", timeout=60)
    n = 0
    for f in (json.loads(d).get("files") if s == 200 else []):
        if f["name"].startswith(SID + "-"):
            for _ in range(20):
                s2, r = cat_delete(f["path"])
                if s2 != 400 or "analysis" not in json.dumps(r):
                    break
                time.sleep(2)
            n += s2 == 200
            info(f"  cleanup {f['name']}: {s2}")
    check(f"cleanup of {SID}-* test files done ({n} deleted)", True)

finish = None
print(f"-- {PASSED} passed, {FAILED} failed")
sys.exit(1 if FAILED else 0)
