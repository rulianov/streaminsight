"""``python -m share_service``: the public page on one port, management and health checks on another."""
from __future__ import annotations

import signal
import sys
import threading

from streamscope import share

from .admin import admin_server
from .config import Config
from .upstream import ClusterSource


def main(argv: list[str] | None = None) -> int:
    if list(sys.argv[1:] if argv is None else argv):
        print("usage: python -m share_service", file=sys.stderr)
        return 2
    cfg = Config.from_env()
    store = share.ShareStore(cfg.data_dir / "shares.json")
    source = ClusterSource(cfg)
    public = share.PublicServer((cfg.bind, cfg.public_port), store, source, cfg.rate_per_minute, cfg.tls_cert, cfg.tls_key,
                                trusted_proxy=cfg.trusted_proxy)
    share.warn_insecure(cfg.public_url)
    admin = admin_server(cfg, store, source)
    stop = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    for server in (public, admin):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"share-service: page on port {cfg.public_port}, management on port {cfg.admin_port}", flush=True)
    stop.wait()
    for server in (public, admin):
        server.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
