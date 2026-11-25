"""`python -m source_registry api | follower | adopt-check`"""
from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .config import Config
from .log import log, set_role


def adopt_check(path: str) -> dict[str, Any]:
    """Structure-only check of a legacy config.json (G2, cutover preparation): how many inputs, which would NOT map to a LiveSource,
    name collisions. Prints ids and reasons only, never values, so it is safe to run next to production data."""
    from .crmap import cr_name, full_item, storable_problem
    with open(path, "rb") as handle:
        settings = json.loads(handle.read())
    streams = settings.get("streams", [])
    report: dict[str, Any] = {"inputs": len(streams), "mappable": 0, "problems": [], "with_passphrase": 0, "name_collisions": []}
    names: dict[str, str] = {}
    for index, raw in enumerate(streams):
        label = raw.get("id") if isinstance(raw, dict) and isinstance(raw.get("id"), str) else f"#{index}"
        try:
            item = full_item(raw)
        except (TypeError, AttributeError):
            report["problems"].append({"id": label, "reason": "entry does not match the input settings"})
            continue
        problem = storable_problem(item) or ("duplicate id" if item["id"] in {v for v in names.values()} else None)
        if problem:
            report["problems"].append({"id": label, "reason": problem})
            continue
        name = cr_name(item["id"])
        if name in names and names[name] != item["id"]:
            report["name_collisions"].append(label)
        names[name] = item["id"]
        report["mappable"] += 1
        report["with_passphrase"] += 1 if item["passphrase"] else 0
    return report


def run_api(cfg: Config) -> int:
    from .api import Context, serve
    from .informer import Informer, SourceCache
    from .k8s import KubeApi
    from .mirror import LegacyClient
    from .metrics import Metrics
    kube = KubeApi()
    cache = SourceCache()
    informer = Informer(kube, cfg.namespace, cache)
    informer.start()
    import os
    from .writer import CrWriter
    writer = CrWriter(kube, cache, cfg, engine=cfg.primary_engine, record=cfg.primary_record or None) if cfg.mode == "primary" else None
    ctx = Context(cfg=cfg, cache=cache, legacy=LegacyClient(cfg.legacy_url), metrics=Metrics(), informer=informer, kube=kube,
                  writer=writer)
    return serve(cfg, ctx)


def run_follower(cfg: Config) -> int:
    from .follower import Follower
    from .informer import Informer, SourceCache
    from .k8s import KubeApi
    from .metrics import Metrics
    kube = KubeApi()
    cache = SourceCache()
    informer = Informer(kube, cfg.namespace, cache)
    informer.start()
    if not informer.wait_synced(60):
        log("follower.informer_not_synced", level="error")
        return 1
    metrics = Metrics()
    follower = Follower(kube, cache, cfg, metrics)
    follower.acquire_lease()

    class Status(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: object) -> None:
            pass

        def _send(self, status: int, body: bytes, ctype: str = "application/json") -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/healthz":
                ok = follower.healthy()
                self._send(200 if ok else 503, json.dumps({"status": "ok" if ok else "stalled"}).encode())
            elif path == "/readyz":
                ok = informer.synced
                self._send(200 if ok else 503, json.dumps({"status": "ready" if ok else "unavailable"}).encode())
            elif path in ("/status", "/v1/status"):
                self._send(200, json.dumps(follower.status()).encode())
            elif path == "/metrics":
                self._send(200, metrics.render().encode(), "text/plain; version=0.0.4")
            else:
                self._send(404, b'{"error":"not found"}')

        do_HEAD = do_GET

    httpd = ThreadingHTTPServer(("0.0.0.0", cfg.http_port), Status)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, name="status", daemon=True).start()
    import signal
    signal.signal(signal.SIGTERM, lambda *_: follower.stop())
    log("follower.started", version=cfg.version, namespace=cfg.namespace)
    follower.run_forever()
    httpd.shutdown()
    informer.stop()
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    role = args.pop(0) if args else "api"
    if role not in ("api", "follower", "adopt-check"):
        print("usage: python -m source_registry api | follower | adopt-check [config.json]", file=sys.stderr)
        return 2
    set_role(role)
    cfg = Config.from_env()
    if role == "adopt-check":
        print(json.dumps(adopt_check(args[0] if args else cfg.config_path), indent=2))
        return 0
    return run_api(cfg) if role == "api" else run_follower(cfg)


if __name__ == "__main__":
    sys.exit(main())
