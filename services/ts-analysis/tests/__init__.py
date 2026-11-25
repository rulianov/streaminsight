from ts_analysis import log as _log

_log.QUIET = True         # structured logs would drown the unittest output

try:                                  # the baseline module (cycle 27 W1); a stand-in only while the baseline predates it
    import streamscope.tsdetect  # noqa: F401
except ImportError:
    import sys
    import types

    def _is_mpegts(path) -> bool:
        try:
            with open(path, "rb") as fh:
                head = fh.read(192 * 5 + 4)
        except OSError:
            return False
        return any(len(head) > size + off and all(head[i * size + off] == 0x47 for i in range(min(5, (len(head) - off) // size))) for size in (188, 192) for off in (0, 4))

    _stub = types.ModuleType("streamscope.tsdetect")
    _stub.is_mpegts = _is_mpegts
    sys.modules["streamscope.tsdetect"] = _stub
