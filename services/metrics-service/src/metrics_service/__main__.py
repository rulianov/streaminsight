"""`python -m metrics_service api | writer | rollup | partitions | migrate`"""
from __future__ import annotations

import sys

from .config import Config
from .log import log, set_role

ROLES = ("api", "writer", "rollup", "partitions", "migrate")


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    role = args.pop(0) if args else "api"
    if role not in ROLES or args:
        print(f"usage: python -m metrics_service {' | '.join(ROLES)}", file=sys.stderr)
        return 2
    set_role(role)
    cfg = Config.from_env()
    cfg.require_db()
    from .store import PgStore
    pooled = role in ("api", "writer") and cfg.db_pool_max > 0         # CronJobs and the migrate Job keep plain connections
    store = PgStore(cfg.db_url, cfg.db_schema, pool_size=cfg.db_pool, pool_max_idle_s=cfg.pool_max_idle_s,
                    raw_retention_hours=cfg.raw_retention_hours, retention_days=cfg.retention_days,
                    ahead_hours=cfg.partitions_ahead_hours, ahead_days=cfg.partitions_ahead_days,
                    pool_max=cfg.db_pool_max if pooled else 0, pool_timeout_s=cfg.db_pool_timeout_s, app_name=f"metrics-service-{role}")
    if role == "migrate":
        log("migrate.done", schema_version=store.migrate(), schema=cfg.db_schema)
        return 0
    if role == "partitions":
        from .partitions import Partitions
        Partitions(store, cfg.raw_retention_hours, cfg.retention_days, cfg.partitions_ahead_hours, cfg.partitions_ahead_days).maintain()
        return 0
    if role == "rollup":
        from . import rollup
        import time as _time
        started = _time.monotonic()
        result = rollup.run(store, cfg.rollup_lag_s, cfg.rollup_budget_s)
        if cfg.report_enabled:                              # cycle 22: report aggregates with what is left of the budget
            from .reports import ReportRollup
            ReportRollup(store, cfg.report_lag_s, cfg.report_retention_days, cfg.report_max_windows).run(
                max(5.0, cfg.rollup_budget_s - (_time.monotonic() - started)))
        return 0 if result["complete"] else 0               # an incomplete run resumes at the watermark next time
    if role == "writer":
        from .writer_app import run_writer
        return run_writer(cfg, store)
    from .api import serve
    return serve(cfg, store)


if __name__ == "__main__":
    sys.exit(main())
