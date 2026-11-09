"""`python -m health_service run | migrate`"""
from __future__ import annotations

import os
import sys
import time

from .config import Config
from .log import log


def _timezone() -> None:
    os.environ.setdefault("TZ", "UTC")           # the PROCESS zone (logs only); message text follows the notification-service timezone setting (tz.py)
    if hasattr(time, "tzset"):
        time.tzset()


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    role = args.pop(0) if args else "run"
    if role not in ("run", "migrate") or args:
        print("usage: python -m health_service run | migrate", file=sys.stderr)
        return 2
    _timezone()
    cfg = Config.from_env()
    cfg.require_db()
    from .store import PgStore
    store = PgStore(cfg.db_url, cfg.db_schema, pool_max=cfg.db_pool_max, pool_api=cfg.db_pool_api, timeout_s=cfg.db_pool_timeout_s, tcp_user_timeout_ms=cfg.db_tcp_user_timeout_ms,
                    app_name=f"health-service-{cfg.pod_name}"[:48])
    if role == "migrate":
        log("migrate.done", schema_version=store.migrate(cfg.initial_event_subject), schema=cfg.db_schema)
        return 0
    from .kube import KubeApi
    from .run import serve
    return serve(cfg, store, KubeApi())


if __name__ == "__main__":
    sys.exit(main())
