"""`python -m source_controller run | render <livesource.yaml>`"""
from __future__ import annotations

import asyncio
import sys

from .config import Config


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    role = args.pop(0) if args else "run"
    if role == "run":
        from .operator import run
        return asyncio.run(run(Config.load()))
    if role == "render":                                         # debugging aid: print the pod the operator would create for a CR file
        import json

        import yaml

        from .model import basis_mbps, desired_resources
        from .podspec import PodBuilder, Templates, classify
        cfg = Config.load()
        cr = yaml.safe_load(open(args[0]))
        cr.setdefault("metadata", {}).setdefault("name", "ls-example")
        mbps, basis = basis_mbps(cr["spec"], None, None, cfg.model)
        resources, _ = desired_resources(cr["spec"], mbps, 0, cfg.model)
        listen = ("node", cfg.listener_port_lo) if classify(cr["spec"], cfg.test_inputs) == "listener-host" else None
        pod = PodBuilder(Templates(cfg.template_dir), cfg.model, test_inputs=cfg.test_inputs).render(cr, image=cfg.default_image or "example/probe-worker:0", version="0", resources=resources,
                                                                        sized_mbps=mbps, basis=basis, active=True, record=False, listen=listen)
        print(json.dumps(pod, indent=2))
        return 0
    print("usage: python -m source_controller run | render <livesource.yaml>", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
