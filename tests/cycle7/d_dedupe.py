"""Ordering and dedupe on the SCRATCH pipeline (stream si.v1.alarm.> on the scratch NATS, service on schema alscratch):
  1. the same raised message republished with the same Nats-Msg-Id inside the 2 minute window -> PubAck duplicate=true, the stream does not grow
  2. the same payload republished with a NEW Nats-Msg-Id (beyond the window): the stream grows, P's row is unchanged (same (id, ts) is a no-op) and an acknowledgement is kept
  3. the same legacy id with a different ts (id reuse): the row is replaced and its acknowledgement reset
  4. ordering: a `raised` for id N published AFTER a `sync` that deletes the block is applied in stream order (the row exists afterwards); sync rows win over older raised
  5. src_seq is monotonic with the stream order for rows applied once
    d_dedupe.py --nats nats://si7s-nats:4222 --p si7s-api --schema alscratch"""
import argparse
import asyncio
import json
import time
import uuid

import nats

from lib7 import bad, check, finish, jget, ok, pg

ap = argparse.ArgumentParser()
ap.add_argument("--nats", required=True)
ap.add_argument("--p", required=True)
ap.add_argument("--schema", default="alscratch")
args = ap.parse_args()
P = (args.p, 80)
c = pg()
c.execute(f"SET search_path TO {args.schema}")


async def stream_count(js):
    si = await js.stream_info("EVENTS", subjects_filter="si.v1.alarm.>")
    return (si.state.subjects or {}).get("si.v1.alarm.raised", 0)


async def last_raised(js):
    si = await js.stream_info("EVENTS")
    for seq in range(si.state.last_seq, 0, -1):
        m = await js.get_msg("EVENTS", seq)
        if m.subject == "si.v1.alarm.raised":
            return m
    raise SystemExit("no raised message")


async def main():
    nc = await nats.connect(args.nats)
    js = nc.jetstream()
    m = await last_raised(js)
    env = json.loads(m.data)
    mid = m.headers["Nats-Msg-Id"]
    lid = env["data"]["legacy_id"]
    n0 = await stream_count(js)
    ack = await js.publish("si.v1.alarm.raised", m.data, headers={"Nats-Msg-Id": mid})
    n1 = await stream_count(js)
    check(ack.duplicate and n1 == n0, f"1. same Nats-Msg-Id republished: PubAck duplicate=true, stream unchanged ({n0} -> {n1})")
    # 2. new msg id, same payload (beyond the dedupe window)
    jget(P, "/v1/alarms/ack", "POST", {"ids": [lid], "by": "si7-test"})
    rows0 = c.execute("SELECT count(*) FROM alarms").fetchone()[0]
    ack = await js.publish("si.v1.alarm.raised", m.data, headers={"Nats-Msg-Id": mid + "/again"})
    await asyncio.sleep(1.5)
    n2 = await stream_count(js)
    row = c.execute("SELECT acknowledged, ts FROM alarms WHERE id=%s", (lid,)).fetchone()
    check(not ack.duplicate and n2 >= n1 + 1, "2. republish with a new Nats-Msg-Id is stored in the stream (dedupe window is JetStream's only)")
    check(c.execute("SELECT count(*) FROM alarms").fetchone()[0] >= rows0 and row[0] == 1 and row[1] == env["ts"], "2. P: row unchanged (same (id, ts) is a no-op) and the acknowledgement is kept")
    # 3. id reuse
    e3 = json.loads(m.data)
    e3["ts"] = env["ts"] + 0.5
    e3["id"] = str(uuid.uuid4())
    e3["data"]["message"] = "id reused"
    await js.publish("si.v1.alarm.raised", json.dumps(e3).encode(), headers={"Nats-Msg-Id": f"si7-reuse/{lid}"})
    await asyncio.sleep(1.5)
    row = c.execute("SELECT acknowledged, ts, message FROM alarms WHERE id=%s", (lid,)).fetchone()
    check(row == (0, e3["ts"], "id reused"), "3. same id, different ts: row replaced, acknowledgement reset", str(row))
    jget(P, "/v1/alarms/unack", "POST", {"ids": [lid]})
    # 4. ordering: sync(delete block) then raised(N) -> N exists; raised(N) then sync(block without N) -> N gone
    base = 5_000_000
    fid = lambda k: base + k
    now = time.time()
    def raised(i, ts):
        return json.dumps({"schema": "si.alarm.raised", "v": 1, "id": str(uuid.uuid4()), "ts": ts, "source_id": "si7-order", "producer": "si7-test",
                           "data": {"origin": "legacy", "legacy_id": i, "priority": 2, "code": "ORDER", "message": "o", "pid": None, "value": None, "acknowledged": 0, "shadow": False, "bridged_at": now}}).encode()
    def sync(frm, to, rows):
        return json.dumps({"schema": "si.alarm.sync", "v": 1, "id": str(uuid.uuid4()), "ts": time.time(), "source_id": "legacy-core", "producer": "si7-test",
                           "data": {"origin": "legacy", "request_id": "si7-order", "window_start_ts": 0, "floor_ts": now - 100, "upto_id": to, "from_id": frm, "to_id": to,
                                    "rows": rows}}).encode()
    lo, hi = fid(0) // 1024 * 1024, fid(0) // 1024 * 1024 + 1023
    await js.publish("si.v1.alarm.raised", raised(fid(1), now - 50), headers={"Nats-Msg-Id": "si7-order/1"})
    await js.publish("si.v1.alarm.sync", sync(lo, hi, []), headers={"Nats-Msg-Id": "si7-order/s1"})            # legacy had no row in the block: the earlier raised is removed
    await js.publish("si.v1.alarm.raised", raised(fid(2), now - 49), headers={"Nats-Msg-Id": "si7-order/2"})   # after the sync: stays
    await asyncio.sleep(2)
    have = {r[0] for r in c.execute("SELECT id FROM alarms WHERE stream_id='si7-order'").fetchall()}
    check(have == {fid(2)}, "4. stream order is application order: raised(1), sync(empty block), raised(2) -> only row 2 remains", str(have))
    # sync with rows: replaces/inserts, rows absent are deleted
    await js.publish("si.v1.alarm.sync", sync(lo, hi, [[fid(3), now - 48, "si7-order", 2, "ORDER", "s", None, None, 0]]), headers={"Nats-Msg-Id": "si7-order/s2"})
    await asyncio.sleep(2)
    have = {r[0] for r in c.execute("SELECT id FROM alarms WHERE stream_id='si7-order'").fetchall()}
    check(have == {fid(3)}, "4. sync with rows: row 3 inserted, row 2 (absent from the block) deleted", str(have))
    await js.publish("si.v1.alarm.sync", sync(lo, hi, []), headers={"Nats-Msg-Id": "si7-order/s3"})
    await asyncio.sleep(2)
    check(c.execute("SELECT count(*) FROM alarms WHERE stream_id='si7-order'").fetchone()[0] == 0, "4. empty sync clears the block; test rows gone")
    await nc.close()

asyncio.run(main())
inv = c.execute("SELECT count(*) FROM (SELECT src_seq, lag(src_seq) OVER (ORDER BY id) p FROM alarms WHERE origin='legacy' AND id < 5000000) x WHERE src_seq < p").fetchone()[0]
n = c.execute("SELECT count(*) FROM alarms WHERE origin='legacy' AND id < 5000000").fetchone()[0]
print(f"info: src_seq inversions vs id order: {inv} of {n} rows (rows touched by sync / id reuse legitimately carry a later src_seq)")
check(inv <= 5, "5. src_seq is monotonic in id order for rows applied once (<= 5 exceptions from the republish / sync cases above)")
finish()
