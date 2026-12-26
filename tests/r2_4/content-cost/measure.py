#!/usr/bin/env python3
"""Replay one transport stream at real speed through the content-check FFmpeg command and report its CPU time.

Runs inside the media image (standard library and ffmpeg only).
  measure.py FILE [--frames key|all] [--loops N] [--streams both|video|audio] [--low-delay] [--trace]
Prints one JSON line. --trace adds showinfo, and records when each frame and detector line appeared.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time

VIDEO = "scale=320:-2:flags=fast_bilinear,blackdetect=d=10:pix_th=0.10,freezedetect=n=-50dB:d=10,metadata=mode=print"
AUDIO = "silencedetect=n=-60dB:d=10"


def command(path, frames="key", loops=1, streams="both", low_delay=False, trace=False):
    cmd = ["nice", "-n", "10", "ffmpeg", "-hide_banner", "-nostdin", "-nostats", "-loglevel", "info", "-threads", "1"]
    if frames == "key":
        cmd += ["-skip_frame:v", "nokey"]
    if low_delay:
        cmd += ["-flags:v", "low_delay"]
    cmd += ["-re"]
    if loops > 1:
        cmd += ["-stream_loop", str(loops - 1)]
    cmd += ["-i", path, "-filter_threads", "1"]
    if streams != "audio":
        cmd += ["-map", "0:v:0", "-vf", VIDEO + (",showinfo=checksum=0" if trace else "")]
    if streams != "video":
        cmd += ["-map", "0:a?", "-af", AUDIO]
    return cmd + ["-f", "null", "-"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("file")
    ap.add_argument("--frames", default="key", choices=("key", "all"))
    ap.add_argument("--loops", type=int, default=1)
    ap.add_argument("--streams", default="both", choices=("both", "video", "audio"))
    ap.add_argument("--low-delay", action="store_true")
    ap.add_argument("--trace", action="store_true")
    a = ap.parse_args()
    cmd = command(a.file, a.frames, a.loops, a.streams, a.low_delay, a.trace)
    start = time.monotonic()
    proc = subprocess.Popen(cmd, stderr=subprocess.PIPE, stdout=subprocess.DEVNULL, text=True, errors="replace")
    events, frames, errors = [], [], 0
    for line in proc.stderr:
        t = round(time.monotonic() - start, 2)
        m = re.search(r"showinfo.* n: *\d+ pts: *\d+ pts_time:([\d.]+)", line)
        if m:
            frames.append((float(m.group(1)), t))
            continue
        m = re.search(r"(lavfi\.(?:black|freezedetect)\S*=\S+|silence_(?:start|end): *\S+|black_start:\S+ black_end:\S+)", line)
        if m:
            events.append((t, m.group(1)))
        elif re.search(r"(?i)error|invalid|corrupt", line):
            errors += 1
    _, status, ru = os.wait4(proc.pid, 0)
    wall = time.monotonic() - start
    cpu = ru.ru_utime + ru.ru_stime
    out = {"file": os.path.basename(a.file), "frames": a.frames, "streams": a.streams, "low_delay": a.low_delay,
           "exit": os.waitstatus_to_exitcode(status), "wall_s": round(wall, 1), "cpu_s": round(cpu, 2),
           "cores": round(cpu / wall, 3), "max_rss_mb": round(ru.ru_maxrss / 1024), "error_lines": errors,
           "events": events}
    if frames:
        base = frames[0][0]
        lag = [t - (pts - base) for pts, t in frames]
        out["frames_out"] = len(frames)
        out["first_frame_at_s"] = frames[0][1]
        # how long after its own stream time a frame left the filters (mid-run values, without the end flush)
        mid = sorted(lag[: max(1, len(lag) * 3 // 4)])
        out["frame_delay_s"] = [round(mid[0], 2), round(mid[len(mid) // 2], 2), round(mid[-1], 2)]
        out["stream_base_pts"] = base
    print(json.dumps(out))


if __name__ == "__main__":
    sys.exit(main())
