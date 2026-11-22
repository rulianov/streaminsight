"""`python -m report_service api | migrate`"""
from __future__ import annotations

import sys

from .config import Config
from .log import log, set_role

ROLES = ("api", "migrate")


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    role = args.pop(0) if args else "api"
    if role not in ROLES or args:
        print(f"usage: python -m report_service {' | '.join(ROLES)}", file=sys.stderr)
        return 2
    set_role(role)
    cfg = Config.from_env()
    cfg.require_db()
    from .store import PgReportStore
    store = PgReportStore(cfg.db_url, cfg.db_schema, pool_max=cfg.db_pool_max if role == "api" else 0, pool_timeout_s=cfg.db_pool_timeout_s,
                          owner=cfg.pod_name, app_name=f"report-service-{role}")
    if role == "migrate":
        log("migrate.done", schema_version=store.migrate(), schema=cfg.db_schema)
        return 0
    from .run import run_api
    return run_api(cfg, store)


if __name__ == "__main__":
    sys.exit(main())
