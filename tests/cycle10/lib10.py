"""In-cluster driver for the cycle 10 gates. Runs in pod si10-drv (the notification-service image: python, nats-py, psycopg, the baseline streamscope), fed through
`kubectl exec -i ... python - <command> [args] < lib10.py` by common.sh (`drv`). Prints `PASS:` / `FAIL:` lines like the other cycles.

Environment (set on the driver pod): NATS_URL, SVC_URL (scratch release Service), MOCK_URL, KV_STATE, KV_BRIDGE, NT_DB_URL + NT_DB_SCHEMA (read-only SELECTs of the scratch schema).
Only FAKE webhook URLs and bot tokens are ever sent anywhere: the constants below (the ones of tests/test_notifications.py) and generated canaries. The mock is the only
destination the scratch release can reach."""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import uuid
from typing import Any

NATS = os.environ.get("NATS_URL", "nats://nats.streaminsight-data.svc:4222")
SVC = os.environ.get("SVC_URL", "http://notification-service-c10.si-c10-scratch.svc")
MOCK = os.environ.get("MOCK_URL", "http://mock-webhook.si-c10-scratch.svc:8080")
KV_STATE = os.environ.get("KV_STATE", "SOURCE_STATE_C10")
KV_BRIDGE = os.environ.get("KV_BRIDGE", "SI_LEGACY_BRIDGE_C10")
TEAMS = "https://prod-12.westus.logic.azure.com:443/workflows/abc/triggers/manual/paths/invoke?sig=SECRETSIG"
SLACK = "https://hooks.slack.com/services/T000/B000/XXXXXXXXXXXXXXXXXXXXXXXX"
TOKEN = "123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsawQ"
FAKE_SECRETS = {TEAMS, SLACK, TOKEN}
ID_BASE = 9_000_000_000_000_000
PASSED = FAILED = 0


def ok(msg: str) -> None:
    global PASSED
    PASSED += 1
    print(f"PASS: {msg}", flush=True)


def bad(msg: str) -> None:
    global FAILED
    FAILED += 1
    print(f"FAIL: {msg}", flush=True)


def check(msg: str, cond: Any, detail: str = "") -> bool:
    ok(msg) if cond else bad(msg + (f" [{detail}]" if detail else ""))
    return bool(cond)


def http(method: str, url: str, body: Any = None, timeout: float = 10, raw: bool = False) -> Any:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data, {"Content-Type": "application/json"}, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        text = r.read()
    return text if raw else json.loads(text or b"{}")


# ---------------------------------------------------------------------------------------------------------------------------------- mock
def mock_reset() -> None:
    http("POST", f"{MOCK}/_reset", {})


def mock_script(replies: list[dict], prefix: str = "") -> None:
    http("POST", f"{MOCK}/_script", {"replies": replies, "path_prefix": prefix})


def mock_requests(after: int = 0) -> list[dict]:
    return http("GET", f"{MOCK}/_requests?after={after}")["items"]


# ---------------------------------------------------------------------------------------------------------------------------------- settings
def channels() -> list[dict]:
    return [{"id": "aaaaaaaa", "type": "slack", "name": "Slack c10", "url": SLACK},
            {"id": "bbbbbbbb", "type": "teams", "name": "Teams c10", "url": TEAMS},
            {"id": "cccccccc", "type": "telegram", "name": "TG c10", "bot_token": TOKEN, "chat_id": "-1001234567890"}]


def put_settings(channel_ids: list[str] = ("aaaaaaaa",), **kw: Any) -> dict:
    rule = {"id": "dddddddd", "name": "c10", "channels": list(channel_ids), "priorities": [1], "alarms": True, "input_state": kw.pop("input_state", False),
            "resolved": True, "repeat_window_s": kw.pop("repeat_window_s", 0), "repeat_digest": True, "health": kw.pop("health", False),
            "inputs": kw.pop("inputs", [])}
    cfg = {"enabled": True, "group_window_s": kw.pop("group_window_s", 0), "max_per_minute": kw.pop("max_per_minute", 60), "input_down_after_s": kw.pop("input_down_after_s", 10),
           "public_url": kw.pop("public_url", ""), "instance_name": kw.pop("instance_name", ""), "channels": channels(), "rules": [rule], **kw}
    current = http("GET", f"{SVC}/api/notifications")
    return http("POST", f"{SVC}/api/notifications", {"settings": cfg, "revision": current["revision"]})


# ---------------------------------------------------------------------------------------------------------------------------------- NATS
def recorded_env(alarm_id: int, ts: float, stream: str, priority: int = 1, code: str = "CC_error", message: str = "c10 synthetic", pid: int | None = 256) -> tuple[str, str]:
    """Same bytes as alarm-service's recorded_event (store.py:91): (Nats-Msg-Id, payload)."""
    msg_id = f"alarm-service/alarms/{alarm_id}/{ts!r}/recorded"
    env = {"schema": "si.alarm.recorded", "v": 1, "id": str(uuid.uuid5(uuid.NAMESPACE_URL, msg_id)), "ts": ts, "source_id": stream, "producer": "alarm-service@c10-synthetic",
           "data": {"alarm_id": alarm_id, "origin": "legacy", "priority": priority, "code": code, "message": message, "pid": pid, "value": None}}
    return msg_id, json.dumps(env, separators=(",", ":"))


async def publish(n: int, interval: float, prefix: str, ledger: str, first: int = 1, priority: int = 1, same: bool = False, code: str = "CC_error") -> None:
    import nats
    nc = await nats.connect(NATS, name="si10-drv")
    js = nc.jetstream()
    keys = []
    for k in range(first, first + n):
        ts = time.time()
        alarm_id = ID_BASE + int(ts) % 1_000_000 * 1000 + k
        stream = prefix if same else f"{prefix}-{k:02d}"
        msg_id, payload = recorded_env(alarm_id, ts, stream, priority, code)
        await js.publish("si.v1.alarm.recorded", payload.encode(), headers={"Nats-Msg-Id": msg_id})
        keys.append({"key": f"a:{alarm_id}:{ts!r}", "subject": stream, "ts": ts})
        print(f"published {k} {stream}", flush=True)
        with open(ledger, "w") as handle:
            json.dump(keys, handle)
        await asyncio.sleep(interval)
    await nc.close()


async def kv_put(bucket: str, key: str, value: dict) -> None:
    import nats
    nc = await nats.connect(NATS, name="si10-drv")
    kv = await nc.jetstream().key_value(bucket)
    await kv.put(key, json.dumps(value).encode())
    await nc.close()


async def kv_feed(bucket: str, bridge: str, specs: list[dict], seconds: float) -> None:
    """Keeps scripted legacy-style entries fresh every 2 s like legacy-bridge-status: spec = {cr, id, name, status, packets: true|false}."""
    import nats
    nc = await nats.connect(NATS, name="si10-drv")
    js = nc.jetstream()
    kv, kb = await js.key_value(bucket), await js.key_value(bridge)
    end = time.time() + seconds
    last: dict[str, float] = {}
    while time.time() < end:
        now = time.time()
        await kb.put("status", json.dumps({"polled_at": now, "ok": True, "count": len(specs)}).encode())
        for s in specs:
            if s.get("packets", True) and not s.get("gone"):
                last[s["id"]] = now
            value = {"id": s["id"], "name": s.get("name", s["id"]), "enabled": True, "status": s.get("status", "running"), "last_packet_at": last.get(s["id"]),
                     "engine_hint": "legacy", "origin": "legacy", "polled_at": now, "error": s.get("error")}
            if s.get("probe"):                                  # a record=probe CR: the probe's own entry (state.kv.schema.json), no bridge involved
                value.update(engine_hint="probe", origin="probe", active=True, shadow=False, published_at=now, pod_uid="c10-pod", boot="c10", cr_name=s["cr"])
                value.pop("polled_at")
            if not s.get("gone"):                               # "gone": the probe pod is deleted, its entry stops being refreshed
                await kv.put(s["cr"], json.dumps(value).encode())
        await asyncio.sleep(2.0)
    await nc.close()


async def kv_create() -> None:
    import nats
    from nats.js.api import KeyValueConfig
    nc = await nats.connect(NATS, name="si10-drv")
    js = nc.jetstream()
    for bucket in (KV_STATE, KV_BRIDGE):
        await js.create_key_value(KeyValueConfig(bucket=bucket, ttl=90, history=1))
    await nc.close()


async def kv_delete() -> None:
    import nats
    nc = await nats.connect(NATS, name="si10-drv")
    js = nc.jetstream()
    for bucket in (KV_STATE, KV_BRIDGE):
        try:
            await js.delete_key_value(bucket)
        except Exception:                                       # noqa: BLE001
            pass
    await nc.close()


async def kv_info(bucket: str) -> None:
    import nats
    nc = await nats.connect(NATS, name="si10-drv")
    try:
        status = await (await nc.jetstream().key_value(bucket)).status()
        check(f"KV {bucket} exists (ttl {status.ttl} s, {status.values} values)", True)
    except Exception as exc:                                    # noqa: BLE001
        check(f"KV {bucket} exists", False, type(exc).__name__)
    await nc.close()


async def events_headroom() -> None:
    import nats
    nc = await nats.connect(NATS, name="si10-drv")
    js = nc.jetstream()
    info = await js.stream_info("EVENTS")
    acct = await js.account_info()
    used, limit = info.state.bytes, info.config.max_bytes
    cap = limit if limit and limit > 0 else (acct.limits.max_storage if acct.limits.max_storage and acct.limits.max_storage > 0 else 0)
    print(json.dumps({"bytes": used, "max_bytes": limit, "account_storage": acct.limits.max_storage, "messages": info.state.messages, "subjects": info.config.subjects}))
    check("EVENTS has a size limit to measure against", cap > 0, f"max_bytes={limit}")
    if cap > 0:
        free = 1 - used / cap
        check(f"G0: EVENTS free bytes >= 40 % ({free:.0%})", free >= 0.40)
    check("EVENTS takes si.v1.alarm.recorded (si.v1.alarm.>)", any(s in ("si.v1.alarm.>", "si.v1.alarm.recorded") for s in info.config.subjects), str(info.config.subjects))
    await nc.close()


async def capture(seconds: float, needles: list[str]) -> int:
    """G11: subscribe to > for a while and count the needles in subjects, headers and payloads."""
    import nats
    nc = await nats.connect(NATS, name="si10-drv")
    hits = 0
    total = 0

    async def cb(msg: Any) -> None:
        nonlocal hits, total
        total += 1
        blob = msg.subject.encode() + bytes(msg.data or b"") + json.dumps(dict(msg.headers or {})).encode()
        hits += sum(1 for n in needles if n.encode() in blob)
    await nc.subscribe(">", cb=cb)
    await asyncio.sleep(seconds)
    await nc.close()
    print(f"captured {total} messages")
    return hits


# ---------------------------------------------------------------------------------------------------------------------------------- database (read only)
def db() -> Any:
    import psycopg
    c = psycopg.connect(os.environ["NT_DB_URL"], autocommit=True)
    c.execute(f'SET search_path TO "{os.environ.get("NT_DB_SCHEMA", "c10scratch")}", public')
    return c


def pg_connections() -> None:
    """G0/G12 helper: PostgreSQL connections held by notification-service pods, from the server side (cap: NT_DB_POOL_MAX per pod)."""
    c = db()
    rows = c.execute("SELECT application_name, count(*) FROM pg_stat_activity WHERE application_name LIKE 'notification-service%' GROUP BY 1 ORDER BY 1").fetchall()
    total = sum(n for _, n in rows)
    print(json.dumps(dict(rows)))
    check(f"notification-service holds {total} PostgreSQL connections (<= 5 per pod, 3 pods + scratch)", total <= 30, str(total))


def deliveries() -> list[dict]:
    rows = db().execute("SELECT id, channel_id, state, attempts, body, count, item_keys, cfg_snapshot, last_error, created_at, finished_at, kind FROM deliveries ORDER BY id").fetchall()
    keys = ("id", "channel_id", "state", "attempts", "body", "count", "item_keys", "snapshot", "error", "created_at", "finished_at", "kind")
    return [dict(zip(keys, r)) for r in rows]


# ---------------------------------------------------------------------------------------------------------------------------------- gate checks
def card_lines(body: dict) -> tuple[int, list[str]]:
    """(item count, 'subject — title' lines) of a Slack card as the monolith renders it. A single card is one item (header '<icon> <subject> — <title>'); a group card has
    '<icon> <n> notifications[ - k sources]' in its header and one '<icon> <subject> — <title>' line per item (at most 8, then '+N more')."""
    text = body["attachments"][0]["blocks"][0]["text"]["text"].split("\n")
    after_icon = text[0].strip("*").split(" ", 1)[1]
    m = re.match(r"(\d+) notifications", after_icon)
    if m:
        return int(m.group(1)), [line.split(" ", 1)[1] for line in text[1:] if not line.startswith("+")]
    return 1, [after_icon]


def check_ledger(ledger: str, expect: int, allow_indoubt: int = 0) -> None:
    """Gate G6 evaluation: 0 duplicate bodies at the mock, sum of item counts == expect, each subject exactly once, ledger keys == delivery item_keys."""
    expected = json.load(open(ledger))
    reqs = [r for r in mock_requests() if r["path"].startswith("/services/")]
    bodies = [r["body"] for r in reqs]
    dup = len(bodies) - len(set(bodies))
    check(f"0 duplicate bodies at the mock ({len(bodies)} requests)", dup <= allow_indoubt, f"{dup} duplicates")
    total, subjects = 0, []
    for body in bodies:
        n, lines = card_lines(json.loads(body))
        total += n
        subjects += [line.split(" — ")[0] for line in lines]
    check(f"item count sums to {expect}", total == expect, f"got {total}")
    want = {e["subject"] for e in expected}
    seen_subjects = {s for s in subjects if s in want}
    hidden = 0                      # a group card shows at most 8 lines and then "+N more": those subjects cannot be seen on the card (the item_keys check below covers them)
    for body in bodies:
        for t in json.loads(body)["attachments"][0]["blocks"][0]["text"]["text"].split("\n"):
            m = re.match(r"\+(\d+) more", t)
            hidden += int(m.group(1)) if m else 0
    check("every subject appears (single cards or group lines; subjects behind '+N more' tolerated)", len(want - seen_subjects) <= hidden, f"missing {sorted(want - seen_subjects)[:5]}, hidden {hidden}")
    wantkeys = {e["key"] for e in expected}
    d = [x for x in deliveries() if x["kind"] == "notify" and set(x["item_keys"]) & wantkeys]      # only this run's deliveries (the schema keeps earlier runs)
    flat = sorted(k for x in d for k in x["item_keys"])
    check("ledger item_keys equal the published keys", flat == sorted(e["key"] for e in expected), f"{len(flat)} vs {len(expected)}")
    check("no delivery is queued, sending or dead", all(x["state"] == "sent" for x in d), str({x["state"] for x in d}))


def leak_scan(needles: list[str]) -> None:
    """G11 (database and API part): none of the needles in any PostgreSQL table of the schema, nor in the API views. The pod logs, Events, ConfigMaps and the Secret check are in the shell."""
    c = db()
    tables = [r[0] for r in c.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = %s", (os.environ.get("NT_DB_SCHEMA", "c10scratch"),)).fetchall()]
    dump = "\n".join(json.dumps([list(map(str, row)) for row in c.execute(f'SELECT * FROM "{t}"').fetchall()]) for t in tables)
    check("G11: 0 canary hits in the PostgreSQL dump", not any(n in dump for n in needles), f"{len(tables)} tables")
    views = [http("GET", f"{SVC}{p}", raw=True).decode() for p in ("/api/notifications", "/v1/notifications/status", "/v1/notifications/deliveries?limit=1000",
                                                                  "/v1/notifications/inputs", "/metrics")]
    check("G11: 0 canary hits in the API views and /metrics", not any(n in v for n in needles for v in views))


def latency(n: int) -> None:
    """G12: alarm ts -> mock received_at for real staging alarms (p99 < 5 s). Items are matched to requests through the stored body."""
    by_body = {x["body"]: x for x in deliveries() if x["state"] == "sent" and x["kind"] == "notify"}
    lat = []
    for r in mock_requests():
        x = by_body.get(r["body"])
        if x:
            lat += [r["received_at"] - i["ts"] for i in x["snapshot"]["items"]]
    lat.sort()
    check(f"G12: {len(lat)} alarms measured (need >= {n})", len(lat) >= n)
    if lat:
        p99 = lat[min(len(lat) - 1, int(len(lat) * 0.99))]
        print(f"latency p50 {lat[len(lat) // 2]:.2f} s  p99 {p99:.2f} s  max {lat[-1]:.2f} s")
        check("G12: p99 < 5 s", p99 < 5.0, f"{p99:.2f}")


async def load(rate: int, seconds: int, keys: int) -> None:
    """G12 load: `rate` alarms/s of distinct sources c10-load-* and `keys` scratch KV entries at 0.5 Hz (legacy-style, healthy) at the same time."""
    import nats
    nc = await nats.connect(NATS, name="si10-drv")
    js = nc.jetstream()
    kv, kb = await js.key_value(KV_STATE), await js.key_value(KV_BRIDGE)
    end, n = time.time() + seconds, 0

    async def keep_kv() -> None:
        while time.time() < end:
            now = time.time()
            await kb.put("status", json.dumps({"polled_at": now, "ok": True, "count": keys}).encode())
            for i in range(keys):
                await kv.put(f"ls-c10-load-{i}", json.dumps({"id": f"c10-load-{i}", "name": f"load {i}", "enabled": True, "status": "running", "last_packet_at": now,
                                                              "engine_hint": "legacy", "polled_at": now, "metrics": {"pad": "x" * 4000}}).encode())
            await asyncio.sleep(2.0)
    task = asyncio.create_task(keep_kv()) if keys else None
    while time.time() < end:
        tick = time.time()
        for _ in range(rate):
            n += 1
            ts = time.time()
            msg_id, payload = recorded_env(ID_BASE + 500_000_000 + n, ts, f"c10-load-{n % 500:03d}")
            await js.publish_async("si.v1.alarm.recorded", payload.encode(), headers={"Nats-Msg-Id": msg_id})
        await asyncio.sleep(max(0.0, 1.0 - (time.time() - tick)))
    if task:
        await task
    print(f"published {n} alarms")
    await nc.close()


G10_CASES = [
    {"settings": {"channels": [{"type": "teams", "name": "x", "url": "https://evil.example.com/hook"}]}},
    {"settings": {"channels": [{"type": "slack", "name": "x", "url": "http://hooks.slack.com/services/a"}]}},
    {"settings": {"channels": [{"type": "slack", "name": "x", "url": "https://hooks.slack.com/other/a"}]}},
    {"settings": {"channels": [{"type": "telegram", "name": "x", "bot_token": "nope", "chat_id": "1"}]}},
    {"settings": {"channels": [{"type": "telegram", "name": "x", "bot_token": TOKEN, "chat_id": "abc"}]}},
    {"settings": {"channels": [{"type": "telegram", "name": "x", "bot_token": TOKEN, "chat_id": "1", "thread_id": "zz"}]}},
    {"settings": {"channels": [{"type": "fax", "name": "x"}]}},
    {"settings": {"channels": [{"type": "slack", "name": "  ", "url": SLACK}]}},
    {"settings": {"channels": ["nope"]}},
    {"settings": {"channels": "nope"}},
    {"settings": {"channels": [{"type": "slack", "name": "n", "url": SLACK}] * 21}},
    {"settings": {"input_down_after_s": "abc"}}, {"settings": {"input_down_after_s": 1}}, {"settings": {"group_window_s": 999}}, {"settings": {"max_per_minute": 0}},
    {"settings": {"heartbeat_interval_s": 5}}, {"settings": {"public_url": "ftp://x"}}, {"settings": {"heartbeat_url": "nope"}},
    {"settings": {"channels": [{"id": "aaaaaaaa", "type": "slack", "name": "n", "url": SLACK}], "rules": [{"name": "r", "channels": ["aaaaaaaa"], "alarms": True}]}},
    {"settings": {"channels": [{"id": "aaaaaaaa", "type": "slack", "name": "n", "url": SLACK}], "rules": [{"name": "r", "channels": ["zzzzzzzz"], "priorities": [1]}]}},
    {"settings": {"channels": [{"id": "aaaaaaaa", "type": "slack", "name": "n", "url": SLACK}],
                  "rules": [{"name": "r", "channels": ["aaaaaaaa"], "priorities": [1], "alarms": False, "input_state": False}]}},
    {"settings": {"channels": [{"id": "aaaaaaaa", "type": "slack", "name": "n", "url": SLACK}],
                  "rules": [{"name": "r", "channels": ["aaaaaaaa"], "priorities": [1], "health_min_severity": "loud"}]}},
    {"settings": {"channels": [{"id": "aaaaaaaa", "type": "slack", "name": "n", "url": SLACK}], "rules": [{"name": "r", "channels": ["aaaaaaaa"], "priorities": [1], "inputs": ["bad id"]}]}},
    {"settings": {"channels": [{"id": "aaaaaaaa", "type": "slack", "name": "n", "url": SLACK}], "rules": [{"name": "r", "channels": ["aaaaaaaa"], "codes": ["bad code!"]}]}},
]


def post_raw(url: str, body: Any, ctype: str = "application/json") -> tuple[int, Any]:
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    req = urllib.request.Request(url, data, {"Content-Type": ctype}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as exc:
        text = exc.read()
        try:
            return exc.code, json.loads(text)
        except ValueError:
            return exc.code, text.decode(errors="replace")


def g10(legacy: str) -> None:
    """Gate G10: the same 24 invalid payloads, the JSON-only guard and a stale revision, to the service and to a SCRATCH legacy-core (never to staging legacy-core)."""
    if "streaminsight-ingest" in legacy or "192.0.2.159" in legacy:
        raise SystemExit("refusing: POSTs go only to a scratch legacy-core, never to staging or production")
    bad_cases = [(f"payload {n}", c, "application/json") for n, c in enumerate(G10_CASES)]
    bad_cases += [("text/plain", {"settings": {}}, "text/plain"), ("stale revision", {"settings": {}, "revision": "stale"}, "application/json")]
    for name, case, ctype in bad_cases:
        a, b = post_raw(f"{legacy}/api/notifications", case, ctype), post_raw(f"{SVC}/api/notifications", case, ctype)
        check(f"G10 {name}: status and text equal ({a[0]})", a == b, f"legacy {a} service {b}")
    a, b = http("GET", f"{legacy}/api/notifications"), http("GET", f"{SVC}/api/notifications")

    def shape(v: Any) -> Any:
        return {k: shape(x) for k, x in v.items()} if isinstance(v, dict) else ([shape(v[0])] if isinstance(v, list) and v else type(v).__name__)
    check("G10: GET keys and types equal", shape({k: v for k, v in a.items() if k != "path"}) == shape({k: v for k, v in b.items() if k != "path"}))


def check_fake_secrets() -> None:
    """Guard 1 of design section 10: every secret fingerprint stored for the scratch release is the fingerprint of one of the three fake constants (or of a generated canary file)."""
    import hashlib
    allowed = {hashlib.sha256(v.encode()).hexdigest()[:16] for v in FAKE_SECRETS}
    extra = os.environ.get("CANARY_FP_FILE", "")
    if extra and os.path.exists(extra):
        allowed |= set(open(extra).read().split())
    row = db().execute("SELECT secret_fp FROM settings WHERE id = 1").fetchone()
    stored = row[0] if isinstance(row[0], dict) else json.loads(row[0])
    unknown = {k for k, v in stored.items() if v not in allowed}
    check(f"guard 1: all {len(stored)} stored secret fingerprints belong to fake constants", not unknown, f"{sorted(unknown)}")


def check_parity() -> None:
    """Gate G3: for every request the mock received, body == json.dumps(render(...)) over the delivery's stored inputs, computed with the MONOLITH's render."""
    os.environ["TZ"] = os.environ.get("NT_SERVER_TZ", "America/New_York"); time.tzset()     # the monolith renders in the SERVER timezone (service: America/New_York), not the driver pod's UTC
    from streamscope.notify import render
    d = {x["body"]: x for x in deliveries() if x["state"] == "sent" and x["kind"] == "notify"}
    reqs = [r for r in mock_requests() if r["method"] == "POST"]
    diffs = 0
    for r in reqs:
        x = d.get(r["body"])
        if x is None:
            diffs += 1
            continue
        snap = x["snapshot"]
        url, payload = render({**snap["channel"], "url": SLACK if snap["channel"]["type"] == "slack" else TEAMS, "bot_token": TOKEN}, snap["items"], snap["cfg"])
        if json.dumps(payload) != r["body"]:
            diffs += 1
    check(f"G3: {len(reqs)} requests, 0 differences against the monolith render", reqs and diffs == 0, f"{diffs} differences")
    check("G3: at least 200 deliveries compared", len(reqs) >= 200, f"{len(reqs)}")
    kinds = {x["snapshot"]["channel"]["type"] for x in d.values()}
    check("G3: 3 channel types", kinds == {"slack", "teams", "telegram"}, str(kinds))


def main(argv: list[str]) -> int:
    cmd, args = argv[0], argv[1:]
    kv = dict(a.split("=", 1) for a in args if "=" in a)
    if cmd == "publish":
        asyncio.run(publish(int(kv.get("n", 50)), float(kv.get("interval", 1.2)), kv.get("prefix", "c10-kill"), kv.get("ledger", "/tmp/ledger.json"), int(kv.get("first", 1)),
                            same=kv.get("same") == "1", code=kv.get("code", "CC_error")))
    elif cmd == "feed":
        asyncio.run(kv_feed(KV_STATE, KV_BRIDGE, json.loads(kv["specs"]), float(kv.get("seconds", 120))))
    elif cmd == "kv-put":
        asyncio.run(kv_put(kv["bucket"], kv["key"], json.loads(kv["json"])))
    elif cmd == "mock-reset":
        mock_reset()
    elif cmd == "mock-script":
        mock_script(json.loads(kv["replies"]), kv.get("prefix", ""))
    elif cmd == "mock-requests":
        print(json.dumps(mock_requests(int(kv.get("after", 0)))))
    elif cmd == "settings":
        ids = kv.get("channels", "aaaaaaaa").split(",")
        extra = json.loads(kv.get("extra", "{}"))
        if "prefix" in kv:                                      # restrict the rule to c10-<prefix>-01..n so real staging alarms never reach the mock
            extra["inputs"] = [f"{kv['prefix']}-{k:02d}" for k in range(1, int(kv.get("n", 50)) + 1)]
        elif "input_list" in kv:
            extra["inputs"] = kv["input_list"].split(",")
        put_settings(ids, **extra)
        print("settings saved")
    elif cmd == "check-ledger":
        check_ledger(kv["ledger"], int(kv.get("expect", 50)), int(kv.get("allow_indoubt", 0)))
    elif cmd == "pg-connections":
        pg_connections()
    elif cmd == "check-fake-secrets":
        check_fake_secrets()
    elif cmd == "check-parity":
        check_parity()
    elif cmd == "kv-create":
        asyncio.run(kv_create())
    elif cmd == "kv-info":
        asyncio.run(kv_info(kv["bucket"]))
    elif cmd == "kv-delete":
        asyncio.run(kv_delete())
    elif cmd == "events-headroom":
        asyncio.run(events_headroom())
    elif cmd == "capture":
        hits = asyncio.run(capture(float(kv.get("seconds", 30)), kv["needles"].split(",")))
        check("G11: 0 canary hits in the NATS capture", hits == 0, str(hits))
    elif cmd == "leak-scan":
        leak_scan(kv["needles"].split(","))
    elif cmd == "latency":
        latency(int(kv.get("n", 30)))
    elif cmd == "load":
        asyncio.run(load(int(kv.get("rate", 50)), int(kv.get("seconds", 60)), int(kv.get("keys", 2000))))
    elif cmd == "g10":
        g10(kv["legacy"])
    elif cmd == "status":
        print(json.dumps(http("GET", f"{SVC}/v1/notifications/status")))
    else:
        print(f"unknown command {cmd}", file=sys.stderr)
        return 2
    print(f"-- {cmd}: {PASSED} passed, {FAILED} failed")
    return 1 if FAILED else 0


if __name__ == "__main__" and len(sys.argv) > 1:
    sys.exit(main(sys.argv[1:]))
