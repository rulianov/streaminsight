"""`python -m probe_gateway [api]`"""
from __future__ import annotations

import sys

from .config import Config
from .log import log, set_role


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    role = args.pop(0) if args else "api"
    if role != "api" or args:
        print("usage: python -m probe_gateway [api]", file=sys.stderr)
        return 2
    set_role(role)
    cfg = Config.from_env()
    from .api import Context, serve
    from .informer import Informer, SourceCache
    from .k8s import KubeApi
    from .metrics import Metrics
    from .natscmd import NatsBus
    cache = SourceCache()
    informer = Informer(KubeApi(), cfg.namespace, cache)
    informer.start()
    log("gateway.starting", version=cfg.version, namespace=cfg.namespace)
    return serve(cfg, Context(cfg=cfg, cache=cache, bus=NatsBus(cfg.nats_url), metrics=Metrics(), informer=informer))


if __name__ == "__main__":
    sys.exit(main())
