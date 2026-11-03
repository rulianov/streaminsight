"""`python -m media_batch api | worker [--class media|audio] | migrate`"""
from __future__ import annotations

import os
import sys

from .config import Config
from .log import log, set_role


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    role = args.pop(0) if args else "api"
    if role not in ("api", "worker", "migrate"):
        print("usage: python -m media_batch api | worker [--class media|audio] | migrate", file=sys.stderr)
        return 2
    if args[:1] == ["--class"] and len(args) == 2:
        os.environ["MB_CLASS"] = args[1]
    elif args:
        print("usage: python -m media_batch api | worker [--class media|audio] | migrate", file=sys.stderr)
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
