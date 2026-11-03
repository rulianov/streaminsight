"""`python -m media_inspector api | worker | migrate`"""
from __future__ import annotations

import sys

from .config import Config
from .log import log, set_role

USAGE = "usage: python -m media_inspector api | worker | migrate"


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    role = args.pop(0) if args else "api"
    if role not in ("api", "worker", "migrate") or args:
        print(USAGE, file=sys.stderr)
        return 2
    set_role(role)
    cfg = Config.from_env()
    cfg.require_db()
    from .store import PgStore
    store = PgStore(cfg.db_url, cfg.db_schema)
    if role == "migrate":
        log("migrate.done", schema_version=store.migrate(), schema=cfg.db_schema)
        return 0
    if role == "worker":
        from .worker import run_worker
        return run_worker(cfg, store)
    from .api import serve
    return serve(cfg, store)


if __name__ == "__main__":
    sys.exit(main())
