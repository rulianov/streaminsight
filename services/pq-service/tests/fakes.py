"""Test doubles for ffprobe and the comparison subprocess."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

FAKE_STREAM = {"index": 0, "codec": "h264", "profile": "High", "width": 480, "height": 270, "sar": 1.0, "dar": 1.7778,
               "pix_fmt": "yuv420p", "bit_depth": 8, "field_order": "progressive", "fps": 29.97,
               "color_range": None, "color_space": None, "color_transfer": None, "color_primaries": None}


def fake_probe(path: Path) -> dict[str, Any]:
    return {"path": str(path), "name": path.name, "format": "mpegts", "duration": 8.0, "streams": [dict(FAKE_STREAM)]}


RESULT = {
    "summary": {"vmaf": {"mean": 93.5, "harmonic_mean": 93.1, "min": 80.0, "p5": 85.0}, "psnr_y": {"mean": 38.0},
                "ssim": {"mean": 0.97}},
    "alignment": {"offset_s": 1.0, "events": []}, "warnings": [],
    "output": {"width": 480, "height": 270, "interlaced": False, "rate": 29.97, "codec": "h264"},
    "compare": {"frames": 3, "extended": False},
    "frames": {"t": [0.0, 0.033, 0.066], "ref_t": [1.0, 1.033, 1.066], "output_frame": [0, 1, 2],
               "reference_frame": [30, 31, 32], "vmaf": [93.0, 94.0, 93.5], "psnr_y": [38.0, 38.1, 37.9],
               "psnr_cb": [40.0, 40.0, 40.0], "psnr_cr": [41.0, 41.0, 41.0], "ssim": [0.97, 0.97, 0.97]},
}

# Replaces `python -m streamscope.worker pq <params> <out>`; behaviour chosen by FAKE_PQ_MODE.
FAKE_WORKER = '''
import json, os, sys, time
mode, out = os.environ.get("FAKE_PQ_MODE", "ok"), sys.argv[2]
def prog(v): print("PROGRESS %.4f" % v, file=sys.stderr, flush=True)
if mode == "ok":
    for v in (0.1, 0.5, 0.9): prog(v); time.sleep(0.05)
    open(out, "w").write(os.environ["FAKE_PQ_RESULT"])
elif mode == "fail":
    prog(0.2); print("noise", file=sys.stderr); print("ERROR: libvmaf exploded", file=sys.stderr, flush=True); sys.exit(1)
elif mode == "hang":
    prog(0.3)
    import subprocess
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])   # like an ffmpeg decoder
    open(os.environ["FAKE_PQ_PIDFILE"], "w").write("%d %d" % (os.getpid(), child.pid))
    time.sleep(600)
'''


def install_fake_worker(tmpdir: Path):
    """Patch subprocess.Popen as seen by pq_jobs so the run loop starts FAKE_WORKER instead of streamscope.worker."""
    import subprocess
    from unittest import mock
    script = tmpdir / "fake_worker.py"
    script.write_text(FAKE_WORKER)
    real = subprocess.Popen

    def popen(cmd, *a, **kw):
        assert cmd[1:4] == ["-m", "streamscope.worker", "pq"], cmd
        return real([sys.executable, str(script), cmd[4], cmd[5]], *a, **kw)
    return mock.patch("streamscope.pq_jobs.subprocess.Popen", popen)


def result_json() -> str:
    return json.dumps(RESULT)
