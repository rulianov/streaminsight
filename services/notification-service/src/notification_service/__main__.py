"""`python -m notification_service run | migrate | import <notifications.json>`"""
from __future__ import annotations

import os
import sys
import time

from .config import Config
from .log import log


def _timezone() -> None:
    os.environ.setdefault("TZ", "UTC")           # the PROCESS zone (logs only); notification text follows the runtime setting (timezone.py)
    if hasattr(time, "tzset"):
        time.tzset()


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    role = args.pop(0) if args else "run"
    if role not in ("run", "migrate", "import") or (role == "import") != (len(args) == 1) or (role != "import" and args):
        print("usage: python -m notification_service run | migrate | import <notifications.json>", file=sys.stderr)
        return 2
    _timezone()
    cfg = Config.from_env()
    cfg.require_db()
    from .store import PgStore
    store = PgStore(cfg.db_url, cfg.db_schema, pool_max=cfg.db_pool_max, pool_api=cfg.db_pool_api, timeout_s=cfg.db_pool_timeout_s,
                    app_name=f"notification-service-{cfg.pod_name}"[:48])
    if role == "migrate":
        log("migrate.done", schema_version=store.migrate(), schema=cfg.db_schema)
        return 0
    from . import notify_vendored
    notify_vendored.set_agent_version(cfg.agent_version)
    from .kube import KubeApi
    from .secrets import WebhookSecrets
    kube = KubeApi()
    webhooks = WebhookSecrets(kube, cfg.namespace, cfg.secret_name)
    if role == "import":
        from .service import SettingsService
        with open(args[0], encoding="utf-8") as handle:
            public = SettingsService(cfg, store, webhooks).import_file(handle.read())
        log("import.done", revision=public["revision"], channels=len(public["settings"]["channels"]), rules=len(public["settings"]["rules"]))
        return 0
    from .run import serve
    return serve(cfg, store, kube, webhooks)


if __name__ == "__main__":
    sys.exit(main())
