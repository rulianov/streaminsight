"""`python -m alarm_service api | ingest | migrate`"""
from __future__ import annotations

import sys

from .config import Config
from .log import log, set_role


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    role = args.pop(0) if args else "api"
    if role not in ("api", "ingest", "migrate") or args:
        print("usage: python -m alarm_service api | ingest | migrate", file=sys.stderr)
        return 2
    set_role(role)
    cfg = Config.from_env()
    cfg.require_db()
    from .store import PgStore
    store = PgStore(cfg.db_url, cfg.db_schema, cfg.id_base, producer=f"alarm-service@{cfg.version}")
    if role == "migrate":
        log("migrate.done", schema_version=store.migrate(), schema=cfg.db_schema, id_base=cfg.id_base)
        return 0
    if role == "ingest":
        from .ingest_app import run_ingest
        return run_ingest(cfg, store)
    from .api import serve
    return serve(cfg, store)


if __name__ == "__main__":
    sys.exit(main())
