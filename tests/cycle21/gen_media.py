"""Synthetic alignment media with exact ground truth (output picture -> reference picture), cycle 21.

Reference: 60 s, 29.97p, 640x360: mandelbrot zoom (0-20 s), black (20-22 s), colour bars (22-26 s), cellular "life"
(26-42 s), rule-110 scrolling automaton (42-60 s), light temporal grain. Outputs are re-encodes of chosen reference
pictures, so the right pairing of every output picture is known.

    python gen_media.py <directory>          # writes *.ts, base360.yuv and truth.json (skips when present)
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import numpy as np

W, H = 640, 360
FRAME_BYTES = W * H * 3 // 2
RATE = "30000/1001"
SCROLL_START_S = 42.0
GENERATOR_VERSION = 1


def _ffmpeg(*args: str, **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True, **kwargs)


def base(directory: Path) -> Path:
    raw = directory / "base360.yuv"
    if raw.is_file():
        return raw
    graph = (f"mandelbrot=s={W}x{H}:r={RATE},trim=duration=20,setpts=PTS-STARTPTS[a];"
             f"color=c=black:s={W}x{H}:r={RATE}:d=2[b];"
             f"smptebars=s={W}x{H}:r={RATE}:d=4[c];"
             f"life=s={W}x{H}:r={RATE}:mold=10:ratio=0.1:life_color=#00ff00:death_color=#c83232,"
             "trim=duration=16,setpts=PTS-STARTPTS[d];"
             f"cellauto=rule=110:s={W}x{H}:r={RATE}:scroll=1,trim=duration=18,setpts=PTS-STARTPTS[e];"
             "[a][b][c][d][e]concat=n=5,noise=alls=3:allf=t,format=yuv420p")
    temporary = raw.with_suffix(".tmp")
    _ffmpeg("-f", "lavfi", "-i", graph, "-f", "rawvideo", str(temporary))
    temporary.replace(raw)
    return raw


def generate(directory: Path) -> dict[str, list[int]]:
    directory.mkdir(parents=True, exist_ok=True)
    marker = directory / "truth.json"
    if marker.is_file():
        data = json.loads(marker.read_text())
        if data.get("_version") == GENERATOR_VERSION:
            return {k: v for k, v in data.items() if not k.startswith("_")}
    frames = np.memmap(base(directory), dtype=np.uint8, mode="r").reshape(-1, FRAME_BYTES)
    count = len(frames)

    def encode(name: str, mapping, vf: str | None = None, rate: str = RATE, extra=(), ts_offset=None) -> Path:
        out = directory / f"{name}.ts"
        command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "rawvideo", "-pix_fmt", "yuv420p",
                   "-s", f"{W}x{H}", "-framerate", rate, "-i", "pipe:0"]
        if vf:
            command += ["-vf", vf]
        command += ["-c:v", "libx264", "-preset", "veryfast", *extra]
        if ts_offset is not None:
            command += ["-output_ts_offset", str(ts_offset)]
        command += ["-f", "mpegts", str(out)]
        process = subprocess.Popen(command, stdin=subprocess.PIPE)
        assert process.stdin is not None
        for k in mapping:
            process.stdin.write(frames[k].tobytes())
        process.stdin.close()
        if process.wait():
            raise RuntimeError(f"encoding {name} failed")
        return out

    truth: dict[str, list[int]] = {}

    def variant(name: str, mapping, **kwargs) -> None:
        mapping = [int(k) for k in mapping]
        encode(name, mapping, **kwargs)
        truth[name] = mapping

    variant("ref", range(count), extra=["-crf", "12", "-g", "60"])
    variant("off37", range(37, count), extra=["-crf", "28", "-g", "60"])
    s = list(range(10, count))
    del s[300:305]
    s = s[:1200] + [s[1199]] * 3 + s[1200:]
    del s[1500]
    variant("dropdup", s, extra=["-crf", "28", "-g", "60"])
    variant("fps25", [min(count - 1, round(j / 25 * 30000 / 1001)) for j in range(int(count / (30000 / 1001) * 25))],
            rate="25", extra=["-crf", "26", "-g", "50"])
    variant("half15", range(1, count, 2), rate="15000/1001", extra=["-crf", "26", "-g", "30"])
    variant("res270", range(12, count), vf="scale=480:270", extra=["-crf", "26", "-g", "60"])
    variant("crop", range(5, count), vf="crop=576:324:32:18,scale=640:360", extra=["-crf", "26", "-g", "60"])
    variant("letterbox", range(5, count), vf="scale=640:270,pad=640:360:0:45", extra=["-crf", "26", "-g", "60"])
    variant("colour", range(20, count), vf="eq=brightness=0.05:contrast=1.15:saturation=1.3",
            extra=["-crf", "26", "-g", "60"])
    variant("crf40", range(50, count), extra=["-crf", "40", "-g", "60"])
    variant("interlaced", range(15, count),
            extra=["-crf", "24", "-g", "60", "-flags", "+ilme+ildct", "-x264opts", "tff=1"])
    variant("static", range(590, 800), extra=["-crf", "26", "-g", "60"])
    # a live capture with a 3 s outage and an encoder restart (PTS reset): two TS files concatenated byte-wise
    first = encode("outage_a", range(0, 600), extra=["-crf", "28", "-g", "60"], ts_offset=10)
    second = encode("outage_b", range(690, count), extra=["-crf", "28", "-g", "60"], ts_offset=1.4)
    (directory / "outage.ts").write_bytes(first.read_bytes() + second.read_bytes())
    truth["outage"] = list(range(0, 600)) + list(range(690, count))
    marker.write_text(json.dumps({**truth, "_version": GENERATOR_VERSION, "_scroll_start": int(SCROLL_START_S * 30000 / 1001)}))
    return truth


if __name__ == "__main__":
    result = generate(Path(sys.argv[1]))
    print({name: len(mapping) for name, mapping in result.items()})
