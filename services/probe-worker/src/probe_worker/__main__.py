"""`python -m probe_worker run | test | nodeprep [--sleep] | check-spec`"""
from __future__ import annotations

import os
import stat
import sys
import time
from pathlib import Path

from . import log as logmod
from .config import ConfigError, Settings, load
from .log import log

USAGE = "usage: python -m probe_worker run | test | nodeprep [--sleep] | check-spec"
NODEPREP_PERIOD_S = 300.0


def cmd_run() -> int:
    try:
        settings = Settings.from_env()
        cfg = load(settings)
    except ConfigError as exc:
        log("config.invalid", level="error", reason=str(exc), fields=list(exc.fields))
        return 2
    logmod.SOURCE = cfg.cr_name
    from .app import Runtime
    return Runtime(cfg).run()


def cmd_check_spec() -> int:
    try:
        cfg = load(Settings.from_env())
    except ConfigError as exc:
        print(f"invalid: {exc} {list(exc.fields)}", file=sys.stderr)
        return 2
    scheme = cfg.legacy["url"].split(":", 1)[0].lower()
    print(f"ok source_id={cfg.source_id} scheme={scheme} ring={cfg.ring_buffer} bind_group={cfg.bind_group_address} shadow={cfg.settings.shadow}")
    return 0


def slot_problems(directory: Path, count: int) -> list[str]:
    """What is wrong with the node-local thumbnail slot directory (design 9.2): it must exist (0777) with slot-0..N-1 (0666)."""
    problems = []
    try:
        mode = stat.S_IMODE(directory.stat().st_mode)
    except OSError:
        return [f"{directory}: missing"]
    if mode & 0o777 != 0o777:
        problems.append(f"{directory}: mode {mode:o}, want 777")
    for index in range(count):
        path = directory / f"slot-{index}"
        try:
            slot_mode = stat.S_IMODE(path.stat().st_mode)
        except OSError:
            problems.append(f"{path.name}: missing")
            continue
        if slot_mode & 0o666 != 0o666:
            problems.append(f"{path.name}: mode {slot_mode:o}, want 666")
    return problems


def cmd_nodeprep(sleep: bool) -> int:
    """DaemonSet main container (uid 10001): keeps the image on the node and re-checks the slot files the initContainer created."""
    directory = Path(os.environ.get("PROBE_SLOT_DIR") or "/var/lib/streamscope/captures/.thumbnail-slots")
    count = int(os.environ.get("PROBE_THUMBNAIL_SLOTS") or 4)
    while True:
        problems = slot_problems(directory, count)
        log("nodeprep.check", level="warning" if problems else "info", problems=problems, slots=count)
        if not sleep:
            return 1 if problems else 0
        time.sleep(NODEPREP_PERIOD_S)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    command = args.pop(0) if args else "run"
    if command == "run" and not args:
        return cmd_run()
    if command == "check-spec" and not args:
        return cmd_check_spec()
    if command == "test" and not args:
        from .inputtest import main as input_test
        return input_test()
    if command == "nodeprep" and args in ([], ["--sleep"]):
        return cmd_nodeprep(bool(args))
    print(USAGE, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
