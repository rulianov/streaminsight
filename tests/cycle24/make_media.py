"""Synthetic media for the cycle 24 cache tests: a reference and encodes (MPEG-TS, H.264), deterministic.

    python tests/cycle24/make_media.py DIR [--seconds 20] [--extra N]

ref-720p.ts (testsrc2 + moving noise, 1280x720 25p), out-1.ts .. out-3.ts (lower bitrates / 540p), and with
--extra N more files fill-<i>.ts (different patterns) whose proxies and indexes fill a small cache.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


def main() -> None:
    out = Path(sys.argv[1])
    args = sys.argv[2:]
    seconds = int(args[args.index("--seconds") + 1]) if "--seconds" in args else 20
    extra = int(args[args.index("--extra") + 1]) if "--extra" in args else 0
    out.mkdir(parents=True, exist_ok=True)
    ref = out / "ref-720p.ts"
    if not ref.exists():
        ffmpeg("-f", "lavfi", "-i", f"testsrc2=size=1280x720:rate=25:duration={seconds}",
               "-vf", "noise=alls=8:allf=t", "-c:v", "libx264", "-preset", "veryfast", "-crf", "14", "-g", "50",
               "-pix_fmt", "yuv420p", "-f", "mpegts", str(ref))
    for i, (size, rate) in enumerate((("1280x720", "1500k"), ("960x540", "900k"), ("1280x720", "600k")), 1):
        target = out / f"out-{i}.ts"
        if not target.exists():
            ffmpeg("-i", str(ref), "-vf", f"scale={size.replace('x', ':')}", "-c:v", "libx264", "-preset", "veryfast",
                   "-b:v", rate, "-g", "50", "-pix_fmt", "yuv420p", "-f", "mpegts", str(target))
    patterns = ["mandelbrot", "smptehdbars", "rgbtestsrc", "testsrc", "cellauto", "life"]
    for i in range(extra):
        target = out / f"fill-{i}.ts"
        if not target.exists():
            source = patterns[i % len(patterns)]
            ffmpeg("-f", "lavfi", "-i", f"{source}=size=1280x720:rate=25" if source not in ("cellauto", "life")
                   else f"{source}=s=1280x720:r=25", "-t", str(seconds), "-vf", f"noise=alls={4 + i}:allf=t,format=yuv420p",
                   "-c:v", "libx264", "-preset", "veryfast", "-crf", "16", "-g", "50", "-f", "mpegts", str(target))
    print("\n".join(sorted(p.name for p in out.glob("*.ts"))))


if __name__ == "__main__":
    main()
