#!/usr/bin/env python3
"""Check the NATS messages of one analysis (docs/design/cycle6-ts-analysis.md 7.7).
usage: events_check.py DUMP.jsonl ANALYSIS_ID DETAIL.json   (DUMP from nats_tool.py dump 'si.v1.>')
 - scte35.event messages of the analysis: count == len(result.scte35) (0 for a failed analysis), data.event == result.scte35[i] exactly
   (including timestamp), source_id == file:<name>, Nats-Msg-Id == ts-analysis/<id>/scte35/<i>, envelope id == uuid5(NAMESPACE_URL, msg id),
   every index exactly once (no duplicates in the stream)
 - exactly one analysis.done message with the right status / error / scte35_count and msg id ts-analysis/<id>/done
Prints a one-line summary, then violations; exit 0 when clean."""
import json
import sys
import uuid
from pathlib import Path

dump, aid, detail = sys.argv[1], int(sys.argv[2]), json.load(open(sys.argv[3]))
msgs = []
for line in open(dump):
    if line.strip():
        m = json.loads(line)
        m["env"] = json.loads(m["data"])
        msgs.append(m)
mine = [m for m in msgs if m["env"].get("data", {}).get("analysis_id") == aid]
sc = [m for m in mine if m["subject"] == "si.v1.scte35.event"]
dn = [m for m in mine if m["subject"] == "si.v1.analysis.done"]
errs = []
result = detail.get("result") or {}
expect = result.get("scte35", []) if detail["status"] == "complete" else []
name = "file:" + Path(detail["path"]).name
if len(sc) != len(expect):
    errs.append(f"scte35.event messages {len(sc)} != len(result.scte35) {len(expect)}")
ids = [m["headers"].get("Nats-Msg-Id") for m in sc]
if len(set(ids)) != len(ids):
    errs.append("duplicate Nats-Msg-Id in the stream")
for i, event in enumerate(expect):
    cand = [m for m in sc if m["headers"].get("Nats-Msg-Id") == f"ts-analysis/{aid}/scte35/{i}"]
    if len(cand) != 1:
        errs.append(f"index {i}: {len(cand)} messages"); continue
    e = cand[0]["env"]
    if e["data"]["event"] != event:
        errs.append(f"index {i}: data.event differs from result.scte35[{i}]")
    if json.dumps(e["data"]["event"]) != json.dumps(event):
        errs.append(f"index {i}: data.event key order differs")
    if e["source_id"] != name or e["data"]["path"] != detail["path"] or e["data"]["origin"] != "file":
        errs.append(f"index {i}: source_id/path/origin {e['source_id']} {e['data']['path']} {e['data']['origin']}")
    if e["id"] != str(uuid.uuid5(uuid.NAMESPACE_URL, f"ts-analysis/{aid}/scte35/{i}")):
        errs.append(f"index {i}: envelope id is not uuid5 of the msg id")
    if e["ts"] != event.get("timestamp"):
        errs.append(f"index {i}: envelope ts {e['ts']} != event.timestamp {event.get('timestamp')}")
if len(dn) != 1:
    errs.append(f"analysis.done messages: {len(dn)}")
else:
    e, h = dn[0]["env"], dn[0]["headers"]
    d = e["data"]
    if h.get("Nats-Msg-Id") != f"ts-analysis/{aid}/done" or e["id"] != str(uuid.uuid5(uuid.NAMESPACE_URL, f"ts-analysis/{aid}/done")):
        errs.append("done: msg id / envelope id")
    if d["status"] != detail["status"] or d["error"] != detail["error"] or d["scte35_count"] != len(expect) or e["source_id"] != name:
        errs.append(f"done payload {d} source {e['source_id']} vs status {detail['status']} error {detail['error']} count {len(expect)}")
print(f"analysis {aid}: {len(sc)} scte35.event (expected {len(expect)}), {len(dn)} analysis.done ({dn[0]['env']['data']['status'] if dn else '-'}), source_id {name}, seqs {[m['seq'] for m in mine]}")
for e in errs:
    print("  VIOLATION", e)
sys.exit(1 if errs else 0)
