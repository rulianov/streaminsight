"""SCRATCH legacy stand-in (pods si8s-legacy / si8s-ref, legacy-core image = the BASELINE streamscope package): the baseline Store on a WAL SQLite file plus the baseline
ApiHandler (so /api/scte35* and DELETE /api/database answer exactly like the monolith), a writer thread (SCTE-35 events derived from a real staging event:
mixed-case streams, three commands, pids 1010/1011/None, crc_ok false, equal-ts ties, file: rows) and /ctl/* switches for the deletion tests.
Also used as the REFERENCE R (rate 0, rows loaded through POST /ctl/load). Never run against legacy-core's data.   usage: w_legacy.py <rate> [ties]"""
import copy
import json
import random
import sys
import threading
import time
import urllib.request
from http.server import ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from streamscope.app import ApiHandler
from streamscope.store import Store

store = Store("/data/streamscope.db")
STREAMS = ["hallmark", "Hallmark-2", "SPORTS1_HD", "sports1_hd", "Zed", "file:Scratch One.ts", "file:b.ts"]
CMDS = ["time_signal", "splice_insert", "splice_null"]
SEG = [("0x34", "Provider Placement Opportunity Start"), ("0x35", "Provider Placement Opportunity End"), ("0x20", "Chapter Start"), ("0x21", "Chapter End"), ("0x30", "Provider Advertisement Start")]
state = {"rate": float(sys.argv[1]) if len(sys.argv) > 1 else 5.0, "n": 0, "ties": len(sys.argv) > 2 and sys.argv[2] == "ties"}
rng = random.Random(11)


def template():
    try:
        u = "http://scte35-service-api.streaminsight-staging.svc.cluster.local/api/scte35?stream_id=hallmark&limit=1"
        r = json.loads(urllib.request.urlopen(u, timeout=5).read())
        if r:
            return r[0]["data"]
    except Exception:                       # noqa: BLE001
        pass
    return {"timestamp": 0, "command": "time_signal", "crc_ok": True, "pid": 1010, "detail": {}, "descriptors": [], "summary": {"event_id": 1, "pts_time": 2}}


TPL = template()


def mk(ts=None):
    e = copy.deepcopy(TPL)
    s = rng.choice(STREAMS)
    cmd = rng.choice(CMDS)
    ts = ts or time.time()
    eid = rng.randrange(1, 10**9)
    e.update({"timestamp": ts, "command": cmd, "pid": rng.choice([1010, 1011, 1010, None]), "crc_ok": rng.random() > 0.08})
    e["detail"] = {"splice_immediate": rng.choice([True, False, None]), "out_of_network": rng.choice([True, False, None])}
    descs = []
    for _ in range(rng.choice([0, 1, 2])):
        h, n = rng.choice(SEG)
        d = copy.deepcopy((TPL.get("descriptors") or [{"tag": 2}])[0])
        d.update({"tag": 2, "segmentation_type_hex": h, "segmentation_type": n, "upid": rng.choice(["", "HLMO_%d" % eid, "a_b%c"])})
        descs.append(d)
    e["descriptors"] = descs
    e["summary"] = dict(e.get("summary") or {}, command=cmd, event_id=eid if cmd != "splice_null" else None, pts_time=rng.randrange(10**9, 10**10) if cmd != "splice_null" else None)
    return s, e


def one(ts=None):
    s, e = mk(ts)
    store.scte35(s, e)
    state["n"] += 1


def writer():
    while True:
        r = state["rate"]
        if r <= 0:
            time.sleep(0.2)
            continue
        one(time.time() if rng.random() > 0.2 else time.time() - rng.random() * 3)
        if state["ties"] and rng.random() < 0.1:
            t = time.time()
            one(t)
            one(t)
        time.sleep(1.0 / r)


class M:
    pass


M.store = store
M.settings = {}
M.delete_stream_history = staticmethod(lambda stream_id, reset_counters=False: store.delete_stream_history(stream_id))


class H(ApiHandler):
    manager = M()

    def do_POST(self):
        u = urlparse(self.path)
        if u.path != "/ctl/load":
            return super().do_POST()
        n = int(self.headers.get("Content-Length", "0"))
        rows = json.loads(self.rfile.read(n))
        with store.lock, store.db:
            store.db.execute("DELETE FROM scte35")
            store.db.executemany("INSERT INTO scte35(id,ts,stream_id,command,event_id,pts_time,data) VALUES(?,?,?,?,?,?,?)", rows)
        body = json.dumps({"loaded": len(rows)}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        if not u.path.startswith("/ctl/"):
            return super().do_GET()
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        op, out = u.path[5:], {}
        try:
            if op == "status":
                pass
            elif op == "rate":
                state["rate"] = float(q["n"])
            elif op == "delete_max":                # next insert reuses the id
                with store.lock:
                    out["deleted"] = store.db.execute("DELETE FROM scte35 WHERE id IN (SELECT id FROM scte35 ORDER BY id DESC LIMIT ?)", (int(q.get("count", 1)),)).rowcount
                    store.db.commit()
            elif op == "delete_stream":
                out["result"] = store.delete_stream_history(q["stream_id"])
            elif op == "clean_all":
                out["result"] = store.clean_database()
            elif op == "idts":
                with store.lock:
                    out["idts"] = [list(r) for r in store.db.execute("SELECT id, ts FROM scte35 WHERE ts >= ? ORDER BY id", (float(q.get("since", 0)),)).fetchall()]
            elif op == "ties":
                state["ties"] = q.get("on", "1") == "1"
            elif op == "burst":
                for _ in range(int(q["n"])):
                    one()
            elif op == "prune_old":
                with store.lock:
                    out["deleted"] = store.db.execute("DELETE FROM scte35 WHERE ts < ?", (time.time() - float(q["seconds"]),)).rowcount
                    store.db.commit()
            else:
                return self.send_error(404)
        except Exception as exc:                    # noqa: BLE001
            out["error"] = repr(exc)
        with store.lock:
            out.update(max_id=store.db.execute("SELECT max(id) FROM scte35").fetchone()[0], rows=store.db.execute("SELECT count(*) FROM scte35").fetchone()[0],
                       rate=state["rate"], written=state["n"])
        body = json.dumps(out).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    threading.Thread(target=writer, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", 8080), H).serve_forever()
