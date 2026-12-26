# Content-check CPU measurement (release 2.4.0, package 4A)

Results: `docs/design/content-check-cost.md`.

- `make_samples.sh OUTDIR`: synthetic transport streams (FFmpeg with libx264 and libx265). On two cores this takes about 45 minutes and needs more than 1 GiB of memory.
- `measure.py FILE [--frames key|all] [--streams both|video|audio] [--loops N] [--trace]`: one replay at real speed, one JSON line.
- `run_all.sh SAMPLEDIR RESULTFILE cpu|detect`: all runs, one at a time.

Run them inside one pod of the media base image (the `BASE_IMAGE` digest in `services/probe-worker/Dockerfile`), CPU limit 2 cores,
memory limit 6 GiB, no priority class, and delete the pod afterwards.
