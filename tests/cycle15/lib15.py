"""In-cluster driver for the cycle 15 gates. Runs in pod si15-drv (the health-service image: python, nats-py, psycopg, the baseline streamscope, the
health_service package), fed through `kubectl exec -i ... python - <command> [args] < lib15.py` by common.sh (`drv`). Prints `PASS:` / `FAIL:` lines like the other
cycles. The same file also runs as the stub-owner server (`serve-stubs`) in pod si15-stubs.

Environment (set on the driver pod): NATS_URL, HS_URL (scratch release Service), MAIN_URL (main release Service, read only), LEGACY_URL (legacy-core Service in the ingest
namespace, GET only), STUBS_URL, KV_NODE (NODE_STATE_C15), KV_STATE (SOURCE_STATE_C15), HS_DB_URL + HS_DB_SCHEMA (read-only SELECTs of the scratch schema).

SAFETY: the driver never calls `DELETE /api/database` on legacy-core or on the main release, never POSTs to the main release, and only publishes to the scratch bucket
NODE_STATE_C15 and the scratch subjects; `serve-stubs` answers the clean-database fan-out of the SCRATCH release only. Pure helpers (`key_paths`, `compare_keys`,
`scenario_samples`, `StubState`) are unit-tested locally by tests/cycle15/test_lib15.py."""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

NATS = os.environ.get("NATS_URL", "nats://nats.streaminsight-data.svc:4222")
HS = os.environ.get("HS_URL", "http://health-service-c15.si-c15-scratch.svc")
MAIN = os.environ.get("MAIN_URL", "http://health-service.streaminsight-ingest.svc")
LEGACY = os.environ.get("LEGACY_URL", "http://legacy-core.streaminsight-ingest.svc")
STUBS = os.environ.get("STUBS_URL", "http://si15-stubs.si-c15-scratch.svc:8080")
KV_NODE = os.environ.get("KV_NODE", "NODE_STATE_C15")
KV_STATE = os.environ.get("KV_STATE", "SOURCE_STATE_C15")
SUBJECT_LIVE = os.environ.get("EVENT_SUBJECT_LIVE", "si.v1.health.c15.event")
SUBJECT_SHADOW = os.environ.get("EVENT_SUBJECT_SHADOW", "si.v1.health.c15.shadow.event")
PASSED = FAILED = 0

# Value differences that are DOCUMENTED deviations of the design (marked S in section 7.1): key paths and JSON types never differ, these VALUES may.
S_VALUE_PATHS = {".version", ".service_uptime_s", ".process.cpu_percent", ".process.rss_bytes", ".process.threads", ".process.pid", ".process.tree_cpu_percent",
                 ".process.tree_rss_bytes", ".process.tree_processes", ".interfaces[]", ".disks[].path", ".inputs.running_analyses"}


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


def http(method: str, url: str, body: Any = None, timeout: float = 10, ctype: str = "application/json") -> tuple[int, Any, dict[str, str]]:
    data = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
    req = urllib.request.Request(url, data, {"Content-Type": ctype} if data is not None else {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw, status, headers = r.read(), r.status, dict(r.headers)
    except urllib.error.HTTPError as exc:
        raw, status, headers = exc.read(), exc.code, dict(exc.headers)
    try:
        return status, json.loads(raw or b"{}"), headers
    except ValueError:
        return status, raw, headers


# ---------------------------------------------------------------------------------------------------------------------------------- pure helpers
def key_paths(obj: Any, prefix: str = "") -> dict[str, str]:
    """Recursive key paths with the JSON type at each (list elements merged), the G2 comparison unit."""
    out: dict[str, str] = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            out.update(key_paths(v, f"{prefix}.{k}"))
    elif isinstance(obj, list):
        out[prefix + "[]"] = "list"
        for v in obj:
            out.update(key_paths(v, prefix + "[]"))
    else:
        out[prefix] = "number" if isinstance(obj, (int, float)) and not isinstance(obj, bool) else type(obj).__name__
    return out


def _empty_lists(paths: dict[str, str]) -> set[str]:
    return {p for p, t in paths.items() if p.endswith("[]") and t == "list" and not any(q.startswith(p + ".") or q.startswith(p + "[]") for q in paths)}


def compare_keys_ex(legacy: Any, new: Any) -> tuple[list[str], list[str], list[str], list[str]]:
    """(paths only in legacy, paths only in new, paths with a different JSON type, paths that differ only because the OTHER side's list was empty).
    A null on one side matches any type (an unset optional value). The last group is DATA, not shape (D-7): the node-agent sees the host's NICs, so the new service can
    report a real `NIC_DOWN enp1s0f1` that legacy-core (pod network namespace) cannot see; an empty `events` list says nothing about the keys of its items."""
    a, b = key_paths(legacy), key_paths(new)
    ea, eb = _empty_lists(a), _empty_lists(b)

    def under(path: str, lists: set[str]) -> bool:
        return any(path.startswith(e + ".") or path.startswith(e + "[]") for e in lists)
    only_a_all, only_b_all = sorted(set(a) - set(b)), sorted(set(b) - set(a))
    data = [p for p in only_a_all if under(p, eb)] + [p for p in only_b_all if under(p, ea)]
    only_a, only_b = [p for p in only_a_all if not under(p, eb)], [p for p in only_b_all if not under(p, ea)]
    types = sorted(p for p in set(a) & set(b) if a[p] != b[p] and "NoneType" not in (a[p], b[p]))
    return only_a, only_b, types, sorted(data)


def compare_keys(legacy: Any, new: Any) -> tuple[list[str], list[str], list[str]]:
    """(paths only in legacy, paths only in new, paths with a different JSON type) without the expected data differences of `compare_keys_ex`."""
    return compare_keys_ex(legacy, new)[:3]


def scenario_samples(name: str, n: int = 12, node: str = "c15-node", base_at: float | None = None, step_s: float = 5.0) -> list[dict[str, Any]]:
    """Synthetic `si.node.state` values for G5/G11/G15/G19. Counters are cumulative, `at` advances by `step_s` per sample (the engine runs on sample time)."""
    at0 = base_at if base_at is not None else time.time()
    boot0 = at0 - 86400 * 30
    out = []
    for i in range(n):
        v: dict[str, Any] = {"schema": "si.node.state", "v": 1, "node": node, "agent": "node-agent@c15", "seq": int(at0 * 1000) + i, "at": at0 + i * step_s,
                             "boot_time": boot0, "hostname": node, "platform": "Linux", "cpu": {"percent": 10.0, "cores": 8, "load": [0.5, 0.5, 0.5]},
                             "memory": {"total_bytes": 1000, "available_bytes": 900, "used_percent": 10.0}, "swap": {"total_bytes": 0, "used_bytes": 0, "used_percent": 0.0},
                             "uptime_s": at0 + i * step_s - boot0,
                             "kernel": {"udp": {"RcvbufErrors": 0, "InErrors": 0}, "softnet": {"processed": 1, "dropped": 0, "time_squeeze": 0}, "oom_kill": 0},
                             "net_core": {"rmem_max": 134217728, "rmem_default": 212992, "netdev_max_backlog": 1000}, "sockstat_udp": {"inuse": 0, "mem_pages": 0},
                             "interfaces": [{"name": "bond0", "up": True, "speed_mbps": 10000, "rx_bytes": 0, "tx_bytes": 0, "rx_errors": 0, "rx_drops": 0, "tx_errors": 0, "tx_drops": 0}],
                             "ipv4": [{"name": "bond0", "address": "192.0.2.1"}], "disks": [{"label": "Database", "path": "node:/c15", "total_bytes": 100, "free_bytes": 60, "used_percent": 40.0}],
                             "errors": []}
        if name == "hicpu":
            v["cpu"]["percent"] = 95.0 if 1 <= i <= 5 else 10.0                              # HIGH_CPU after 3 samples, HIGH_CPU_OK at the first sample < 80
        elif name == "himem":
            v["memory"]["used_percent"] = 95.0 if 1 <= i <= 4 else 10.0
        elif name == "swap":
            v["swap"] = {"total_bytes": 1000, "used_bytes": 600, "used_percent": 60.0 if 1 <= i <= 5 else 0.0}
        elif name == "disklow":
            v["disks"][0].update(used_percent=95.0 if 1 <= i <= 4 else 40.0, free_bytes=5 if 1 <= i <= 4 else 60)
        elif name == "nicdown":
            v["interfaces"][0]["up"] = not (2 <= i <= 4)
        elif name == "udp":
            v["kernel"]["udp"] = {"RcvbufErrors": 0 if i < 2 else 500, "InErrors": 0 if i < 2 else 500}
        elif name == "oom":
            v["kernel"]["oom_kill"] = 0 if i < 2 else 3
        elif name == "reboot":
            if i >= 4:
                v["boot_time"] = at0 + 4 * step_s - 3                                        # one new boot time from sample 4 on: ONE HOST_REBOOT
        elif name == "decrease":
            v["kernel"]["udp"] = {"RcvbufErrors": 900 if i < 4 else 10, "InErrors": 900 if i < 4 else 10}
        elif name == "rmemlow":
            v["net_core"]["rmem_max"] = 212992
        elif name != "idle":
            raise ValueError(f"unknown scenario {name}")
        out.append(v)
    return out


POISON = {"bad-json": b"{not json", "wrong-schema": json.dumps({"schema": "si.other", "v": 1}).encode(), "negative-counter": b"", "nan": b"", "oversize": b"x" * (300 * 1024)}


def poison_values(node: str = "c15-node") -> dict[str, bytes]:
    good = scenario_samples("idle", 1, node)[0]
    neg = json.loads(json.dumps(good))
    neg["kernel"]["oom_kill"] = -5
    nan = json.dumps(good).replace('"percent": 10.0', '"percent": NaN')
    return {**POISON, "negative-counter": json.dumps(neg).encode(), "nan": nan.encode()}


class StubState:
    """The behaviour of the stub owners of G8 (one server, one prefix per owner): modes ok | down (connection closed) | 500 | slow."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.mode = {k: "ok" for k in ("legacy", "ts", "alarm", "scte", "metrics", "reg")}
        self.running = 0
        self.calls: list[dict[str, Any]] = []
        self.counts = {"legacy": {"analyses": 2, "alarms": 4, "scte35": 1, "metrics": 100, "pid_metrics": 50, "srt_metrics": 3}, "ts": {"analyses": 5}, "alarm": {"alarms": 7},
                       "scte": {"scte35": 9}, "metrics": {"samples_1s": 11, "samples_1m": 12, "pid_1m": 13, "srt_1m": 14, "rollup_dirty": 15}}

    def reset(self) -> None:
        self.__init__()

    def answer(self, owner: str, method: str, path: str, body: Any) -> tuple[int, Any] | None:
        """None = drop the connection."""
        with self.lock:
            self.calls.append({"owner": owner, "method": method, "path": path, "body": body, "at": time.time()})
            mode = self.mode.get(owner, "ok")
        if mode == "down":
            return None
        if mode == "500":
            return 500, {"error": "boom"}
        if mode == "slow":
            time.sleep(40)
        if path == "/v1/analyses/stats":
            return 200, {"running": self.running}
        if method == "GET" and path.startswith("/v1/alarms"):
            return 200, {"items": []}                           # the alarm merge of /api/health: no receiver alarms
        if owner == "legacy" and method == "DELETE" and path == "/api/database":
            return 200, {"deleted": self.counts["legacy"], "warning": "w"}
        if method == "POST" and path == "/v1/admin/purge":
            if (body or {}).get("confirmation") != "DELETE":
                return 400, {"error": "type DELETE to confirm purge"}
            return 200, {"deleted": self.counts.get(owner, {})}
        if method == "DELETE" and owner in ("ts", "reg"):
            return 200, {"deleted": {"analyses": 1} if owner == "ts" else {"metrics": 3}, "counters_reset": False}
        return 404, {"error": "not found"}


def serve_stubs(port: int) -> None:
    state = StubState()

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a: Any) -> None:
            pass

        def _reply(self, status: int, doc: Any) -> None:
            raw = json.dumps(doc).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _handle(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length else b""
            body = json.loads(raw) if raw else None
            path = self.path.split("?", 1)[0]
            if path == "/_ctl":
                for k in ("mode",):
                    for owner, mode in (body or {}).get(k, {}).items():
                        state.mode[owner] = mode
                if "running" in (body or {}):
                    state.running = int(body["running"])
                if (body or {}).get("reset"):
                    state.reset()
                return self._reply(200, {"mode": state.mode, "running": state.running})
            if path == "/_calls":
                return self._reply(200, {"calls": state.calls})
            owner, _, rest = path.lstrip("/").partition("/")
            res = state.answer(owner, self.command, "/" + rest, body)
            if res is None:
                self.connection.close()
                return
            self._reply(*res)
        do_GET = do_POST = do_DELETE = _handle

    ThreadingHTTPServer(("0.0.0.0", port), H).serve_forever()


# ---------------------------------------------------------------------------------------------------------------------------------- NATS
async def _js():
    import nats
    nc = await nats.connect(NATS, name="si15-drv")
    return nc, nc.jetstream()


async def kv_create() -> None:
    from nats.js.api import KeyValueConfig
    nc, js = await _js()
    await js.create_key_value(KeyValueConfig(bucket=KV_NODE, history=1, ttl=60, max_value_size=262144, max_bytes=16 * 1024 * 1024))
    await js.create_key_value(KeyValueConfig(bucket=KV_STATE, history=1, ttl=30, max_value_size=65536))
    await nc.close()


async def kv_delete() -> None:
    nc, js = await _js()
    for b in (KV_NODE, KV_STATE):
        try:
            await js.delete_key_value(b)
        except Exception:                                       # noqa: BLE001
            pass
    await nc.close()


async def kv_info(bucket: str, ttl: int | None, history: int | None, max_value: int | None, max_bytes: int | None) -> None:
    nc, js = await _js()
    try:
        st = await (await js.key_value(bucket)).status()
        cfg = st.stream_info.config
        check(f"KV {bucket} exists", True)
        if ttl is not None:
            check(f"KV {bucket} TTL {ttl} s", int(round(cfg.max_age or 0)) == ttl, str(cfg.max_age))
        if history is not None:
            check(f"KV {bucket} history {history}", cfg.max_msgs_per_subject == history, str(cfg.max_msgs_per_subject))
        if max_value is not None:
            check(f"KV {bucket} max value {max_value}", cfg.max_msg_size == max_value, str(cfg.max_msg_size))
        if max_bytes is not None:
            check(f"KV {bucket} max bucket {max_bytes}", cfg.max_bytes == max_bytes, str(cfg.max_bytes))
    except Exception as exc:                                    # noqa: BLE001
        check(f"KV {bucket} exists", False, type(exc).__name__)
    await nc.close()


async def js_reservation() -> None:
    """G0: the reserved bytes of every stream (KV buckets included) stay within the account's storage limit (maxSize)."""
    nc, js = await _js()
    acct = await js.account_info()
    limit = acct.limits.max_storage
    total, rows = 0, {}
    infos = await js.streams_info()
    for info in infos:
        mb = info.config.max_bytes if info.config.max_bytes and info.config.max_bytes > 0 else 0
        total += mb
        rows[info.config.name] = mb
    print(json.dumps({"reserved": total, "limit": limit, "streams": rows}))
    check("G0: JetStream reserved total <= maxSize", limit in (None, -1, 0) or total <= limit, f"{total} > {limit}")
    events = next((i for i in infos if i.config.name == "EVENTS"), None)
    check("G0: EVENTS carries si.v1.health.>", bool(events) and any(s in ("si.v1.health.>", "si.v1.>", ">") for s in events.config.subjects),
          str(events.config.subjects if events else None))
    await nc.close()


async def put_samples(samples: list[dict[str, Any]], interval: float, key: str | None = None, pods: bool = False) -> None:
    nc, js = await _js()
    kv = await js.key_value(KV_NODE)
    for v in samples:
        k = key or "".join(c if c.isalnum() or c in "-_" else "_" for c in v["node"])
        await kv.put(k, json.dumps(v).encode())
        await asyncio.sleep(interval)
    await nc.close()


async def put_raw(key: str, values: dict[str, bytes]) -> None:
    nc, js = await _js()
    kv = await js.key_value(KV_NODE)
    for name, raw in values.items():
        try:
            await kv.put(key, raw)
            print(f"put poison {name}: {len(raw)} bytes", flush=True)
        except Exception as exc:                                # noqa: BLE001  (the bucket's 256 KiB value limit may refuse the oversize one: also fine)
            print(f"put poison {name}: refused by NATS ({type(exc).__name__})", flush=True)
        await asyncio.sleep(1.5)
    await nc.close()


async def listen(subjects: list[str], seconds: float) -> list[dict[str, Any]]:
    """Messages published on `subjects` (stream EVENTS) during the next `seconds`, with their Nats-Msg-Id."""
    nc, js = await _js()
    got: list[dict[str, Any]] = []

    async def cb(msg: Any) -> None:
        try:
            env = json.loads(msg.data)
        except ValueError:
            env = {"raw": msg.data[:200].decode(errors="replace")}
        got.append({"subject": msg.subject, "msg_id": (msg.headers or {}).get("Nats-Msg-Id"), "env": env, "at": time.time()})
    from nats.js.api import ConsumerConfig, DeliverPolicy
    subs = [await js.subscribe(s, cb=cb, config=ConsumerConfig(deliver_policy=DeliverPolicy.NEW), stream="EVENTS") for s in subjects]
    await asyncio.sleep(seconds)
    for s in subs:
        await s.unsubscribe()
    await nc.close()
    return got


async def kv_status_feed(entries: list[dict[str, Any]], seconds: float) -> None:
    """Scratch SOURCE_STATE_C15 entries (keys = CR names), refreshed every 2 s. Used by G18 (2,000 synthetic entries) and G14."""
    nc, js = await _js()
    kv = await js.key_value(KV_STATE)
    end = time.time() + seconds
    while time.time() < end:
        now = time.time()
        for e in entries:
            v = {"id": e["id"], "name": e["id"], "enabled": True, "status": "running", "engine_hint": "probe", "origin": "probe", "active": True, "shadow": False, "published_at": now,
                 "pod": "p-" + e["id"], "pod_uid": "u", "node": "c15-node", "boot": "b", "cr_name": e["cr"], "metrics": {"bitrate_bps": 1000}, "last_packet_at": now}
            await kv.put(e["cr"], json.dumps(v).encode())
        await asyncio.sleep(2.0)
    await nc.close()


async def kv_get(bucket: str, key: str) -> Any:
    nc, js = await _js()
    try:
        e = await (await js.key_value(bucket)).get(key)
        return {"revision": e.revision, "value": json.loads(e.value) if e.value else None}
    except Exception as exc:                                    # noqa: BLE001
        return {"error": type(exc).__name__}
    finally:
        await nc.close()


async def kv_purge_bridge_events_cursor() -> Any:
    """The ONE write of the driver against a production bucket: remove the events-bridge cursor key `SI_LEGACY_BRIDGE/events` so a restarted bridge begins at the current
    maximum legacy row (first-start semantics, no backfill). Used only by 10b-switch-real.sh after the user's go-ahead (design 12 step 5, rollback)."""
    nc, js = await _js()
    try:
        await (await js.key_value("SI_LEGACY_BRIDGE")).purge("events")
        return {"purged": "SI_LEGACY_BRIDGE/events"}
    finally:
        await nc.close()


async def events_window(subjects: list[str], hours: float) -> list[dict[str, Any]]:
    """Every message of the last `hours` on `subjects` (stream EVENTS), as {subject, ts, code, source, origin, node, msg_id}."""
    import datetime as dt
    from nats.js.api import ConsumerConfig, DeliverPolicy
    nc, js = await _js()
    out: list[dict[str, Any]] = []
    start = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)
    for subject in subjects:
        sub = await js.pull_subscribe(subject, stream="EVENTS", config=ConsumerConfig(deliver_policy=DeliverPolicy.BY_START_TIME, opt_start_time=start.isoformat()))
        while True:
            try:
                msgs = await sub.fetch(500, timeout=3)
            except Exception:                                   # noqa: BLE001  (timeout: no more messages)
                break
            for m in msgs:
                try:
                    env = json.loads(m.data)
                    d = env.get("data", {})
                    out.append({"subject": m.subject, "ts": env.get("ts"), "code": d.get("code"), "source": d.get("source"), "origin": d.get("origin"), "node": d.get("node"), "message": d.get("message"),
                                "msg_id": (m.headers or {}).get("Nats-Msg-Id")})
                except ValueError:
                    pass
                await m.ack()
        await sub.unsubscribe()
    await nc.close()
    return out


# The node-agent does not watch these interfaces (config.py DEFAULT_NIC_EXCLUDE; legacy-core on the host network sees every pod's veth), so legacy events about them have no shadow counterpart by design.
NIC_EXCLUDED = re.compile(r"^(lo|veth.*|cni.*|flannel.*|cali.*|vxlan.*|tunl.*|kube-ipvs.*|docker.*)$")
_NIC_MESSAGE = re.compile(r"^Interface (\S+) ")


def on_excluded_nic(event: dict[str, Any]) -> bool:
    m = _NIC_MESSAGE.match(str(event.get("message") or ""))
    return bool(m and NIC_EXCLUDED.match(m.group(1)))


COUNTER_CODES = {"KERNEL_UDP_DROPS", "KERNEL_BACKLOG_DROPS", "OOM_KILL", "KERNEL_UDP_ERRORS", "NIC_RX_DROPS", "NIC_RX_ERRORS"}


def g9_compare(legacy: list[dict[str, Any]], shadow: list[dict[str, Any]]) -> tuple[list[str], int]:
    """G9: per hour and code, threshold/state events must be equal in count, counter events within +/-1 (the sampling phase of the two samplers differs).
    Returns (problems, hours compared)."""
    def bucket(events: list[dict[str, Any]]) -> dict[tuple[int, str], int]:
        out: dict[tuple[int, str], int] = {}
        for e in events:
            key = (int(e["ts"] // 3600), str(e["code"]).split(":")[0])
            out[key] = out.get(key, 0) + 1
        return out
    a, b = bucket(legacy), bucket(shadow)
    problems = []
    for key in sorted(set(a) | set(b)):
        n_l, n_s = a.get(key, 0), b.get(key, 0)
        limit = 1 if key[1] in COUNTER_CODES else 0
        if abs(n_l - n_s) > limit:
            problems.append(f"hour {key[0]} {key[1]}: legacy {n_l} vs shadow {n_s}")
    return problems, len({k[0] for k in set(a) | set(b)})


# ---------------------------------------------------------------------------------------------------------------------------------- database (read only)
def db() -> Any:
    import psycopg
    c = psycopg.connect(os.environ["HS_DB_URL"], autocommit=True)
    c.execute(f'SET search_path TO "{os.environ.get("HS_DB_SCHEMA", "hs15scratch")}", public')
    return c


def pg_kill_backends(prefix: str) -> int:
    """D-8: terminate the PostgreSQL backends of the pods whose application_name starts with `prefix` (same role: allowed). A NetworkPolicy does not cut connections that are
    already ESTABLISHED (conntrack), so the G14 blackhole must first drop the pooled connections; the pool's reconnects then hit the blocked path. Never matches this driver."""
    if not prefix.startswith("health-service-"):
        raise SystemExit("refusing: the prefix must start with health-service-")
    with db() as c:
        rows = c.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE application_name LIKE %s AND pid <> pg_backend_pid()", (prefix + "%",)).fetchall()
    return len(rows)


def pg_connections(prefix: str, cap_per_pod: int = 5, pods: int | None = None) -> None:
    import psycopg
    with psycopg.connect(os.environ["HS_DB_URL"], autocommit=True) as c:
        rows = c.execute("SELECT application_name, count(*) FROM pg_stat_activity WHERE application_name LIKE %s GROUP BY 1 ORDER BY 1", (prefix + "%",)).fetchall()
        total_all = c.execute("SELECT count(*) FROM pg_stat_activity").fetchone()[0]
    per_pod: dict[str, int] = {}
    for name, n in rows:
        pod = name.rsplit("-", 1)[0]
        per_pod[pod] = per_pod.get(pod, 0) + n
    print(json.dumps({"by_application": dict(rows), "per_pod": per_pod, "server_total": total_all}))
    check(f"every {prefix}* pod holds <= {cap_per_pod} connections", all(n <= cap_per_pod for n in per_pod.values()), str(per_pod))
    if pods is not None:
        check(f"{prefix}* total <= {cap_per_pod * pods}", sum(per_pod.values()) <= cap_per_pod * pods, str(sum(per_pod.values())))
    check("server total connections < 70 of max_connections=100", total_all < 70, str(total_all))


# ---------------------------------------------------------------------------------------------------------------------------------- HTTP gates
def load(base: str, paths: list[str], n: int, workers: int, rps: float = 0.0, seconds: float = 0.0) -> dict[str, Any]:
    """n requests (or `rps` for `seconds`), `workers` concurrent, over `paths`; returns status counts. G13: n=1000 workers=40. G16: rps=6 seconds=...."""
    counts: dict[str, int] = {}
    lock = threading.Lock()

    def one(i: int) -> None:
        try:
            status = http("GET", base + paths[i % len(paths)], timeout=15)[0]
        except Exception as exc:                                # noqa: BLE001
            status = type(exc).__name__
        with lock:
            counts[str(status)] = counts.get(str(status), 0) + 1
    if rps:
        end, i = time.time() + seconds, 0
        with ThreadPoolExecutor(max_workers=workers) as ex:
            while time.time() < end:
                ex.submit(one, i)
                i += 1
                time.sleep(1.0 / rps)
    else:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            list(ex.map(one, range(n)))
    return counts


def compare_urls(legacy_url: str, new_url: str, path: str, require_same_values: bool = False) -> None:
    ls, lb, _ = http("GET", legacy_url + path, timeout=15)
    hs, hb, _ = http("GET", new_url + path, timeout=15)
    check(f"{path}: both answer 200", ls == 200 and hs == 200, f"{ls}/{hs}")
    only_l, only_h, types, data = compare_keys_ex(lb, hb)
    if data:
        print(f"INFO: {path}: {len(data)} key path(s) exist on one side only because the other side's list is empty (expected data difference, e.g. a real NIC_DOWN event the pod cannot see): {data[:6]}")
    check(f"{path}: no key path only in legacy", not only_l, str(only_l[:10]))
    check(f"{path}: no key path only in health-service", not only_h, str(only_h[:10]))
    check(f"{path}: JSON types equal at every path", not types, str(types[:10]))
    if require_same_values:
        check(f"{path}: byte-identical", json.dumps(lb, sort_keys=True) == json.dumps(hb, sort_keys=True))


def status_compare(legacy_url: str, new_url: str, seconds: float, every: float) -> None:
    """G6: /api/status of legacy-core (L) and health-service (H) every `every` s: order equal, key sets equal per item, id/name/url/enabled/status equal in >= 99 %."""
    samples = mism = order_bad = keys_bad = 0
    end = time.time() + seconds
    while time.time() < end:
        try:
            lb, hb = http("GET", legacy_url + "/api/status")[1], http("GET", new_url + "/api/status")[1]
        except Exception:                                       # noqa: BLE001
            time.sleep(every)
            continue
        samples += 1
        lid, hid = [s["id"] for s in lb["streams"]], [s["id"] for s in hb["streams"]]
        order_bad += lid != hid
        for a, b in zip(lb["streams"], hb["streams"]):
            if set(a) != set(b):
                keys_bad += 1
            if any(a.get(k) != b.get(k) for k in ("id", "name", "url", "enabled", "status")):
                mism += 1
        time.sleep(every)
    items = max(samples, 1)
    check(f"G6: {samples} samples, order equal in all", order_bad == 0, str(order_bad))
    check("G6: per-item key sets equal", keys_bad == 0, str(keys_bad))
    check("G6: id/name/url/enabled/status equal in >= 99 % of items", mism <= 0.01 * items * max(len(lb["streams"]), 1), f"{mism} mismatches")


def clean(scope: str, **extra: Any) -> tuple[int, Any]:
    status, body, _ = http("DELETE", f"{HS}/api/database", {"confirmation": "DELETE", "scope": scope, **extra}, timeout=180)
    return status, body


def stubs_ctl(**doc: Any) -> None:
    http("POST", f"{STUBS}/_ctl", doc)


def stub_calls() -> list[dict[str, Any]]:
    return http("GET", f"{STUBS}/_calls")[1]["calls"]


def g8() -> None:
    """G8 on the SCRATCH release with stub owners: every scope path, legacy texts, refusal while analyses run (nothing deleted), owner down -> 502 naming it, retry completes,
    key mapping, 409 on a concurrent clean (second request while the stub is slow), audit rows. NEVER against legacy-core or the main release."""
    stubs_ctl(reset=True)
    runs0 = len(http("GET", f"{HS}/v1/maintenance/runs?limit=200")[1]["items"])               # earlier runs stay in the table: count the NEW rows only
    check("legacy text: missing confirmation", http("DELETE", f"{HS}/api/database", {"scope": "all"})[:2] == (400, {"error": "type DELETE to confirm database cleanup"}))
    check("legacy text: bad scope", http("DELETE", f"{HS}/api/database", {"confirmation": "DELETE", "scope": "x"})[:2] == (400, {"error": "scope must be all, analysis or stream"}))
    check("legacy text: stream without id", clean("stream")[1] == {"error": "select an input"})
    check("legacy text: analysis without id", clean("analysis")[1] == {"error": "select a valid analysis record"})
    stubs_ctl(running=2)
    n_before = len(stub_calls())
    st, body = clean("all")
    check("running analyses refuse with the legacy text", (st, body) == (400, {"error": "wait for running analyses to finish before clearing the database"}), str((st, body)))
    check("nothing was deleted (only the stats call)", [c["path"] for c in stub_calls()[n_before:]] == ["/v1/analyses/stats"])
    stubs_ctl(running=0)
    st, body = clean("all")
    check("scope all: 200 and the six legacy keys with mapped sums", st == 200 and body.get("deleted") == {"analyses": 7, "alarms": 11, "scte35": 10, "metrics": 111, "pid_metrics": 63, "srt_metrics": 17}
          and body.get("warning") == "w", str(body))
    purges = [c for c in stub_calls() if c["path"] == "/v1/admin/purge"]
    check("every native owner got confirmation, scope and before_ts", len(purges) == 4 and all(p["body"]["confirmation"] == "DELETE" and p["body"]["scope"] == "all"
                                                                                           and isinstance(p["body"]["before_ts"], float) for p in purges))
    stubs_ctl(mode={"scte": "down"})
    st, body = clean("all")
    check("owner down: 502 naming it, counts so far", st == 502 and body.get("error") == "scte35-service is unavailable; records were partly deleted, retry" and "deleted" in body, str(body))
    stubs_ctl(mode={"scte": "ok"})
    st, body = clean("all")
    check("retry completes", st == 200, str((st, body)))
    stubs_ctl(mode={"legacy": "down"})
    st, body = clean("all")
    check("legacy-core down: 502, nothing else deleted", st == 502 and body.get("error") == "legacy-core is unavailable; nothing was deleted", str(body))
    stubs_ctl(mode={"legacy": "ok"})
    check("scope analysis relays ts-analysis", clean("analysis", analysis_id=5)[0] == 200)
    check("scope stream relays source-registry", clean("stream", stream_id="x")[0] == 200)
    stubs_ctl(mode={"alarm": "slow"})
    first = {}
    t = threading.Thread(target=lambda: first.update(r=clean("all")))
    t.start()
    time.sleep(3)
    st, body = clean("all")
    check("a concurrent clean answers 409", (st, body) == (409, {"error": "a database cleanup is already running"}), str((st, body)))
    stubs_ctl(mode={"alarm": "ok"}, reset=False)
    t.join(90)
    # D-7: audit rows are checked only AFTER the slow clean finished (its row is written when it ends: listing earlier gave 7 of 8). Rows: refused-while-running 400, scope all 200,
    # owner down 502, retry 200, legacy down 502, analysis 200, stream 200, the slow clean = 8; validation 400s and the concurrent 409 write no row.
    new, deadline = [], time.time() + 60
    while time.time() < deadline:
        rows = http("GET", f"{HS}/v1/maintenance/runs?limit=200")[1]["items"]
        new = rows[: max(0, len(rows) - runs0)]                                      # newest first
        if len(new) >= 8 and all(r.get("finished_at") is not None for r in new):
            break
        time.sleep(2)
    check("every clean is audited, failures included (8 new rows)", len(new) >= 8 and any(r["status"] == 502 for r in new) and any(r["status"] == 400 for r in new), f"{len(new)} new rows")


# ---------------------------------------------------------------------------------------------------------------------------------- main
def main(argv: list[str]) -> int:
    cmd, args = argv[0], argv[1:]
    kv = dict(a.split("=", 1) for a in args if "=" in a)
    if cmd == "kv-create":
        asyncio.run(kv_create())
    elif cmd == "kv-delete":
        asyncio.run(kv_delete())
    elif cmd == "kv-info":
        asyncio.run(kv_info(kv["bucket"], int(kv["ttl"]) if "ttl" in kv else None, int(kv["history"]) if "history" in kv else None,
                            int(kv["max_value"]) if "max_value" in kv else None, int(kv["max_bytes"]) if "max_bytes" in kv else None))
    elif cmd == "js-reservation":
        asyncio.run(js_reservation())
    elif cmd == "play":
        samples = scenario_samples(kv["scenario"], int(kv.get("n", 12)), kv.get("node", "c15-node"), step_s=float(kv.get("step", 5)))
        asyncio.run(put_samples(samples, float(kv.get("interval", 1.0))))
        print(f"played {len(samples)} samples of {kv['scenario']}")
    elif cmd == "put-values":
        asyncio.run(put_samples(json.loads(kv["json"]), float(kv.get("interval", 1.0))))
    elif cmd == "poison":
        asyncio.run(put_raw(kv.get("key", "c15-node"), poison_values()))
    elif cmd == "listen":
        got = asyncio.run(listen(kv["subjects"].split(","), float(kv.get("seconds", 30))))
        print(json.dumps(got))
    elif cmd == "feed-status":
        asyncio.run(kv_status_feed(json.loads(kv["entries"]), float(kv.get("seconds", 60))))
    elif cmd == "pg-connections":
        pg_connections(kv.get("prefix", "health-service"), int(kv.get("cap", 5)), int(kv["pods"]) if "pods" in kv else None)
    elif cmd == "pg-kill-backends":
        print(json.dumps({"terminated": pg_kill_backends(kv["prefix"])}))
    elif cmd == "db-query":
        c = db()
        print(json.dumps(c.execute(kv["sql"]).fetchall(), default=str))
    elif cmd == "kv-get":
        print(json.dumps(asyncio.run(kv_get(kv["bucket"], kv["key"])), default=str))
    elif cmd == "kv-purge-bridge-events-cursor":
        print(json.dumps(asyncio.run(kv_purge_bridge_events_cursor())))
    elif cmd == "events-window":
        print(json.dumps(asyncio.run(events_window(kv["subjects"].split(","), float(kv.get("hours", 24))))))
    elif cmd == "g9-compare":
        legacy = [e for e in json.load(open(kv["file"])) if e["subject"] == "si.v1.health.event" and e.get("origin") != "health-service" and not on_excluded_nic(e)]
        shadow = [e for e in json.load(open(kv["file"])) if e["subject"] == "si.v1.health.shadow.event"]
        problems, hours = g9_compare(legacy, shadow)
        check(f"G9: {hours} hour(s) compared, {len(legacy)} legacy / {len(shadow)} shadow events", hours > 0)
        check("G9: codes equal per hour, counter events within +/-1", not problems, "; ".join(problems[:8]))
        check("G9: every shadow event is on the shadow subject and carries origin health-service", all(e["origin"] == "health-service" for e in shadow))
    elif cmd == "get":
        status, body, headers = http("GET", kv["url"])
        print(json.dumps({"status": status, "body": body, "headers": headers}, default=str))
    elif cmd == "post":
        status, body, headers = http("POST", kv["url"], json.loads(kv.get("json", "{}")))
        print(json.dumps({"status": status, "body": body, "headers": headers}, default=str))
    elif cmd == "compare":
        compare_urls(kv.get("legacy", LEGACY), kv.get("new", MAIN), kv["path"], kv.get("same") == "1")
    elif cmd == "status-compare":
        status_compare(kv.get("legacy", LEGACY), kv.get("new", MAIN), float(kv.get("seconds", 3600)), float(kv.get("every", 5)))
    elif cmd == "load":
        counts = load(kv.get("base", HS), kv["paths"].split(","), int(kv.get("n", 1000)), int(kv.get("workers", 40)), float(kv.get("rps", 0)), float(kv.get("seconds", 0)))
        print(json.dumps(counts))
        bad_n = sum(n for s, n in counts.items() if not s.startswith("2"))
        check(f"load: {sum(counts.values())} requests, non-2xx = {bad_n}", bad_n <= int(kv.get("allow", 0)), str(counts))
    elif cmd == "g8":
        g8()
    elif cmd == "stubs-ctl":
        stubs_ctl(**json.loads(kv["json"]))
    elif cmd == "serve-stubs":
        serve_stubs(int(kv.get("port", 8080)))
    else:
        print(f"unknown command {cmd}", file=sys.stderr)
        return 2
    print(f"-- {cmd}: {PASSED} passed, {FAILED} failed")
    return 1 if FAILED else 0


if __name__ == "__main__" and len(sys.argv) > 1:
    sys.exit(main(sys.argv[1:]))
