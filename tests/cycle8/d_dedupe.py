"""Ordering, dedupe and poison messages on the SCRATCH pipeline (scratch NATS stream EVENTS, service on schema scscratch). Nothing here touches the shared NATS or the real database.
   1. ts-analysis shape: one row (analysis origin, native id >= 1e9, data = json.dumps(event)); same Nats-Msg-Id again -> PubAck duplicate=true, stream and rows unchanged
   2. same payload under a NEW Nats-Msg-Id (beyond the 2 min window) -> stream grows, rows unchanged (UNIQUE event_uuid)
   3. bridge shape: (id, ts) again = no-op; same id with another ts = replaced (id reuse)
   4. poison messages (both keys, neither key + ts-analysis producer, malformed JSON, schema violation) are skipped and counted, the cursor advances, the next valid event is stored
   5. order: raised(1), sync(empty block), raised(2) -> only 2 remains; sync with rows inserts / deletes; a phantom legacy row is removed by anti-entropy
    d_dedupe.py --nats nats://si8s-nats:4222 --p si8s-api --ingest si8s-ingest --schema scscratch"""
import argparse
import asyncio
import json
import time
import uuid

import nats

from lib8 import check, finish, http_req, jget, pg

ap = argparse.ArgumentParser()
ap.add_argument("--nats", required=True)
ap.add_argument("--p", required=True)
ap.add_argument("--ingest", required=True)
ap.add_argument("--schema", default="scscratch")
args = ap.parse_args()
P = (args.p, 80)
c = pg(args.schema)
NS = uuid.UUID("6ba7b811-9dad-11d1-80b4-00c04fd430c8")


def metric(name):
    t = http_req((args.ingest, 80), "/metrics")[2].decode()
    return sum(float(l.split()[-1]) for l in t.splitlines() if l.startswith(name))


async def count(js, subj="si.v1.scte35.event"):
    si = await js.stream_info("EVENTS", subjects_filter="si.v1.scte35.>")
    return (si.state.subjects or {}).get(subj, 0)


async def main():
    nc = await nats.connect(args.nats)
    js = nc.jetstream()
    now = time.time()
    st, rows = jget(("si8s-legacy", 80), "/api/scte35?limit=1")
    E = rows[0]["data"]
    E["timestamp"] = now
    wst = jget(P, "/v1/scte35/stats")[1]["window_start_ts"]
    aid = 9_000_000 + int(now) % 100000

    def ta_env(i, uid=None):
        return {"schema": "si.scte35.event", "v": 1, "id": uid or str(uuid.uuid5(NS, f"si8-ta/{aid}/{i}")), "ts": now, "source_id": "file:si8-dedupe.ts",
                "producer": "ts-analysis@1.1.0", "data": {"origin": "file", "analysis_id": aid, "path": "/x/si8-dedupe.ts", "event": E}}

    def br_env(lid, ts, stream="si8-order"):
        return {"schema": "si.scte35.event", "v": 1, "id": str(uuid.uuid5(NS, f"si8-br/{lid}/{ts!r}")), "ts": ts, "source_id": stream, "producer": "legacy-bridge@1.1.0",
                "data": {"origin": "live", "legacy_id": lid, "analysis_id": None, "path": None,
                         "columns": {"command": E["command"], "event_id": E["summary"].get("event_id"), "pts_time": E["summary"].get("pts_time")},
                         "event": dict(E, timestamp=ts), "shadow": False, "bridged_at": time.time()}}

    def pub(env, mid):
        return js.publish("si.v1.scte35.event", json.dumps(env).encode() if not isinstance(env, bytes) else env, headers={"Nats-Msg-Id": mid})

    # 1. ts-analysis
    n0 = await count(js)
    e1 = ta_env(0)
    t_pub = time.time()
    ack = await pub(e1, f"ts-analysis/{aid}/scte35/0")
    vis = None
    while time.time() - t_pub < 10:
        if c.execute("SELECT 1 FROM scte35 WHERE analysis_id=%s", (aid,)).fetchone():
            vis = time.time() - t_pub
            break
        await asyncio.sleep(0.05)
    check(vis is not None and vis < 5, f"1. native event visible in the database {vis if vis is None else round(vis, 2)} s after publish (< 5 s)")
    await asyncio.sleep(0.5)
    r = c.execute("SELECT id, origin, kind, analysis_id, data, ts, stream_id FROM scte35 WHERE analysis_id=%s", (aid,)).fetchall()
    check(len(r) == 1 and r[0][0] >= 10**9 and r[0][1] == "analysis" and r[0][2] == "file" and r[0][4] == json.dumps(E) and r[0][5] == E["timestamp"],
          "1. ts-analysis event stored: native id >= 1e9, origin analysis, kind file, data = json.dumps(event), ts = event.timestamp", str(r)[:200])
    n1 = await count(js)
    ack = await pub(e1, f"ts-analysis/{aid}/scte35/0")
    check(ack.duplicate, f"1. same Nats-Msg-Id again: PubAck duplicate=true, nothing stored (stream was {n1})")
    # 2. new Nats-Msg-Id, same envelope id (a true redelivery: identical payload)
    cf0 = metric("scte35_ingest_conflicting_duplicates_total")
    ack = await pub(e1, f"ts-analysis/{aid}/scte35/0/again")
    await asyncio.sleep(1.5)
    check(not ack.duplicate and await count(js) >= n1 + 1, "2. new Nats-Msg-Id is accepted by the stream (dedupe window is JetStream's only)")
    check(c.execute("SELECT count(*) FROM scte35 WHERE analysis_id=%s", (aid,)).fetchone()[0] == 1, "2. rows unchanged: UNIQUE event_uuid makes the consumer idempotent beyond the window")
    cf1 = metric("scte35_ingest_conflicting_duplicates_total")
    check(cf1 - cf0 == 0, f"2. a true redelivery (identical payload) does not count as a conflicting duplicate (+{cf1 - cf0:.0f})")
    # 2b. F1 (fixed in 1.0.1): the same event key (same uuid5) carrying a DIFFERENT event is still not stored (row kept) but is now COUNTED, with a warning log
    e1b = ta_env(0)
    e1b["data"]["event"] = dict(E, command="splice_null", timestamp=now + 1)
    e1b["ts"] = now + 1
    await pub(e1b, f"ts-analysis/{aid}/scte35/0/reused-id")
    await asyncio.sleep(1.5)
    cmd_now = c.execute("SELECT command FROM scte35 WHERE analysis_id=%s", (aid,)).fetchone()[0]
    cf2 = metric("scte35_ingest_conflicting_duplicates_total")
    check(cmd_now == E["command"], f"2b. conflicting duplicate under the OLD key: stored row kept ({cmd_now})")
    check(cf2 - cf1 == 1, f"2b. scte35_ingest_conflicting_duplicates_total +1 for the conflicting duplicate (+{cf2 - cf1:.0f})")
    # 3. bridge shape
    lid = 8_000_000
    ts = time.time()
    await pub(br_env(lid, ts), f"legacy-core/scte35/{lid}/{ts!r}")
    await asyncio.sleep(1.5)
    r0 = c.execute("SELECT ts, src_seq, data FROM scte35 WHERE id=%s", (lid,)).fetchone()
    check(r0 is not None and r0[0] == ts, "3. bridge event stored under its legacy id")
    await pub(br_env(lid, ts), f"legacy-core/scte35/{lid}/{ts!r}/again")
    await asyncio.sleep(1.5)
    r1 = c.execute("SELECT ts, src_seq FROM scte35 WHERE id=%s", (lid,)).fetchone()
    check(r1 == r0[:2], "3. same (id, ts) again is a no-op (src_seq unchanged)", f"{r0[:2]} -> {r1}")
    ts2 = ts + 0.25
    await pub(br_env(lid, ts2), f"legacy-core/scte35/{lid}/{ts2!r}")
    await asyncio.sleep(1.5)
    r2 = c.execute("SELECT ts, src_seq FROM scte35 WHERE id=%s", (lid,)).fetchone()
    check(r2[0] == ts2 and r2[1] > r0[1], "3. same id with another ts replaces the row (legacy id reuse)", str(r2))
    # 4. poison
    rej0 = metric("scte35_events_rejected_total")
    last0 = jget(P, "/v1/scte35/stats")[1]["last_seq"]
    both = br_env(8_000_001, time.time())
    both["data"]["analysis_id"] = 77
    neither = ta_env(1)
    del neither["data"]["analysis_id"]
    schemaviol = br_env(8_000_002, time.time())
    del schemaviol["data"]["event"]
    for env, mid in ((both, "si8-poison/both"), (neither, "si8-poison/neither"), (b"{not json", "si8-poison/json"), (schemaviol, "si8-poison/schema")):
        await pub(env, mid)
    ok_ts = time.time()
    await pub(br_env(8_000_003, ok_ts), f"legacy-core/scte35/8000003/{ok_ts!r}")
    await asyncio.sleep(2.5)
    rej1 = metric("scte35_events_rejected_total")
    check(rej1 - rej0 == 4, f"4. four poison messages counted in scte35_events_rejected_total (+{rej1 - rej0:.0f})")
    check(c.execute("SELECT count(*) FROM scte35 WHERE id IN (8000001, 8000002)").fetchone()[0] == 0, "4. poison messages stored nothing")
    check(c.execute("SELECT count(*) FROM scte35 WHERE id = 8000003").fetchone()[0] == 1, "4. the valid event after them is stored (cursor advanced, no stall)")
    s = jget(P, "/v1/scte35/stats")[1]
    check(s["last_seq"] >= last0 + 5, f"4. ingest cursor advanced past the poison messages ({last0} -> {s['last_seq']})")
    # 5. order
    base = 8_100_000
    lo, hi = base // 1024 * 1024, base // 1024 * 1024 + 1023
    t_ = time.time()

    def sync(rows, req="si8-order"):
        return {"schema": "si.scte35.sync", "v": 1, "id": str(uuid.uuid4()), "ts": time.time(), "source_id": "legacy-core", "producer": "legacy-bridge@1.1.0",
                "data": {"origin": "legacy", "request_id": req, "window_start_ts": wst, "floor_ts": max(wst, t_ - 100), "upto_id": hi, "from_id": lo, "to_id": hi, "rows": rows}}

    await pub(br_env(base + 1, t_ - 5), "si8-order/1")
    await js.publish("si.v1.scte35.sync", json.dumps(sync([])).encode(), headers={"Nats-Msg-Id": "si8-order/s1"})
    await pub(br_env(base + 2, t_ - 4), "si8-order/2")
    await asyncio.sleep(1.5)
    have = {r[0] for r in c.execute("SELECT id FROM scte35 WHERE id BETWEEN %s AND %s", (lo, hi)).fetchall()}
    check(have == {base + 2}, "5. stream order is application order: event(1), sync(empty block), event(2) -> only 2 remains", str(have))
    row3 = [base + 3, t_ - 3, "si8-order", E["command"], None, None, json.dumps(E)]
    await js.publish("si.v1.scte35.sync", json.dumps(sync([row3])).encode(), headers={"Nats-Msg-Id": "si8-order/s2"})
    await asyncio.sleep(1.5)
    have = {r[0] for r in c.execute("SELECT id FROM scte35 WHERE id BETWEEN %s AND %s", (lo, hi)).fetchall()}
    check(have == {base + 3}, "5. sync with rows: row 3 inserted, row 2 (absent from the block) deleted", str(have))
    # native rows are never part of the sync block delete
    check(c.execute("SELECT count(*) FROM scte35 WHERE analysis_id=%s", (aid,)).fetchone()[0] == 1, "5. sync deletes legacy rows only: the native row survives")
    # anti-entropy: row 3 is a phantom (the stand-in has no such id): removed within 3 periods (20 s each)
    t0 = time.time()
    gone = False
    while time.time() - t0 < 100:
        if c.execute("SELECT count(*) FROM scte35 WHERE id BETWEEN %s AND %s OR id BETWEEN 8000000 AND 8000003", (lo, hi)).fetchone()[0] == 0:
            gone = True
            break
        time.sleep(3)
    check(gone, f"5. phantom legacy rows (ids 8.0M..8.1M) removed by anti-entropy after {time.time() - t0:.0f} s", "")
    check(c.execute("SELECT count(*) FROM scte35 WHERE analysis_id=%s", (aid,)).fetchone()[0] == 1, "5. the native analysis row is not touched by anti-entropy")
    cf2 = metric("scte35_ingest_conflicting_duplicates_total")
    # 2c. F1 new key format ts-analysis/<id>.<created_ms>/scte35/<i>: the SAME analysis id reused later (other created_ms) is a different uuid and is stored, nothing dropped
    def new_key_env(created_ms, command, ts_):
        e = ta_env(0, uid=str(uuid.uuid5(NS, f"ts-analysis/{aid}.{created_ms}/scte35/0")))
        e["data"]["event"] = dict(E, command=command, timestamp=ts_); e["ts"] = ts_
        return e
    await pub(new_key_env(1111, "splice_insert", now + 2), f"ts-analysis/{aid}.1111/scte35/0")
    await pub(new_key_env(2222, "time_signal", now + 3), f"ts-analysis/{aid}.2222/scte35/0")
    await asyncio.sleep(2.0)
    cmds = sorted(r[0] for r in c.execute("SELECT command FROM scte35 WHERE analysis_id=%s", (aid,)).fetchall())
    check(len(cmds) == 3, f"2c. two later analyses that reuse analysis id {aid} with distinct created_ms are both stored (3 rows for the id, none dropped)", str(cmds))
    cf3 = metric("scte35_ingest_conflicting_duplicates_total")
    check(cf3 - cf2 == 0, f"2c. distinct keys raise no conflict (+{cf3 - cf2:.0f})")
    await nc.close()

asyncio.run(main())
finish()
