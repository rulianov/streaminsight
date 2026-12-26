# Cost of the content check (black, frozen, silent): measurement 4A

## Verdict

**The stop rule is met: key-frames-only checking of a normal HD channel costs 0.045 to 0.09 CPU core (limit 0.25). 4B can go ahead**, with these conditions:

1. Decode **key frames only**. Decoding all frames costs 0.23 to 0.60 core per HD channel and breaks the rule.
2. Use `freezedetect=n=-50dB`. The `-60dB` first planned missed the frozen picture in every H.264 and HEVC sample.
3. **H.264 without regular IDR frames cannot be checked this way.** It must show "content not checked", never OK.
4. The "found within 15 s" target holds for H.264 only with key frames about 1 s apart. At 4 s it took about 20 s.

The other half of the stop rule (receiver lag and packet drops) can only be judged in the 4B trial.

## Command

```bash
nice -n 10 ffmpeg -hide_banner -nostdin -nostats -loglevel info -threads 1 -skip_frame:v nokey -i pipe:0 -filter_threads 1 \
  -map 0:v:0 -vf scale=320:-2:flags=fast_bilinear,blackdetect=d=10:pix_th=0.10,freezedetect=n=-50dB:d=10,metadata=mode=print \
  -map '0:a?' -af silencedetect=n=-60dB:d=10 \
  -f null -
```

The measurement replayed files with `-re`; `pipe:0` input was not measured. The CPU runs used `-60dB` and `-map 0:a`; neither change affects decoding cost.

Reading the output:

- **Black:** `blackdetect` prints its summary only when black ends. Take the start from the `lavfi.black_start` metadata line, and raise the fault if no
  `black_end` follows within the duration (the detector needs its own timer).
- **Frozen:** `lavfi.freezedetect.freeze_start` appears once the duration is reached. A black picture can also count as frozen, so black takes precedence.
- **Silent:** `silence_start` / `silence_end`, one filter per sound track. Tracks are told apart only by the `[silencedetect @ address]` prefix.
  A single silent channel inside a track with sound is not reported.

## How it was measured

- One Kubernetes node: Intel Xeon E5-2699 v4, 2.2 GHz, `schedutil` governor, shared with the live monitoring. Pod limit 2 cores, no priority class.
- FFmpeg 9.0.2 from the media base image of the probe (same version and build options as a running probe).
- One stream at a time, replayed at real speed for 60 s (a 20 s file looped). CPU = user + system time of FFmpeg divided by elapsed time.
- Synthetic streams: moving test pattern with grain, constant bitrate, two AC-3 tracks (5.1 and stereo), GOP fixed. Real pictures may cost somewhat
  more or less. Key-frame cost grows with the number of key frames per second.

## CPU (cores per channel)

| Stream | Key-frame spacing | Key frames only | All frames | Memory, key frames |
|---|---|---|---|---|
| H.264 720p60, 8 Mb/s | 1 s | **0.067** | 0.41 | 37 MB |
| H.264 1080i30, 8 Mb/s | 1 s | **0.085** | 0.40 | 46 MB |
| H.264 1080p60, 12 Mb/s | 1 s | **0.091** | 0.52 | 46 MB |
| HEVC 1080p30, 5 Mb/s | 2 s | **0.056** | 0.39 | 58 MB |
| HEVC 1080p60, 8 Mb/s | 2 s | **0.059** | 0.60 | 59 MB |
| MPEG-2 720p60, 15 Mb/s | 0.5 s | **0.045** | 0.24 | 32 MB |
| MPEG-2 1080i30, 15 Mb/s | 0.5 s | **0.057** | 0.23 | 37 MB |
| HEVC 2160p60 10-bit, 20 Mb/s | 2 s | **0.105** | 1.02, and 2.8 times slower than real time | 220 MB |

Of the 0.085 core for H.264 1080i, sound alone is 0.025 and picture alone 0.066.

## H.264 without regular IDR frames ("open GOP")

A test stream with one IDR at the start and only recovery-point I frames after it gave **3 pictures in 20 s** with key frames only, both from the
start and when joined in the middle. So nothing is detected. With a looped file it also produced a false "frozen", from comparing the rare IDR frames.
FFmpeg's decoder options (`low_delay`, `showall`, `output_corrupt`, `nointra`, dropping non-key packets) did not help. Modes that do work are too expensive:

| `-skip_frame` | 1080i30 | 1080p60 |
|---|---|---|
| `bidir` (skip B frames) | 0.26 core | 0.34 core |
| `noref` (skip non-reference frames) | 0.38 core | 0.45 core |

4B should count the pictures that come out and report "content not checked: no regular key frames" when none arrives for several seconds.

How common this is on real channels is not known. In the HD test recordings already stored on the system whose headers could be read, H.264 had an IDR
about every second and HEVC had regular CRA frames (handled correctly). That is a small sample, not a survey of the monitored channels.

## Detection

Fault samples of 154 s: black, frozen and silent stretches of 25 s between normal picture and sound. Seconds from the start of the fault until the
detector can raise it (10 s duration):

| Sample | Black | Frozen | Silent |
|---|---|---|---|
| H.264 1080i30, GOP 1 s | 12 | 14 | 10 |
| HEVC 360p30, GOP 2 s | 12 | about 14 (computed, not timed) | 10 |
| MPEG-2 360p60, GOP 0.5 s | 10 | 10 | 10 |
| H.264 360p30, GOP 4 s | **20** | **20** | 10 |

- The small samples are enough for timing because the detector scales to 320 px; CPU figures come only from the table above.
- **Why long GOPs are slow in H.264:** FFmpeg holds back two decoded key frames for reordering, so the delay is about two GOPs.
  `-flags low_delay` does not change it. Spacing of 2 s was not timed for H.264 and may exceed 15 s.
- **False hits:** none on the normal parts of the fault samples or on the normal CPU samples (`-45`, `-50`, `-55` and `-60dB`).

| `freezedetect` noise level | Frozen picture found (4 samples) | Still picture, moving box of 0.4 % of the area | Box of 4 % or more |
|---|---|---|---|
| `-60dB` | MPEG-2 only | no false hit | no false hit |
| `-55dB` | HEVC missed, others partly late | no false hit | no false hit |
| `-50dB` | all 4, start reported 0.5 to 2.5 s late | **reported frozen** | no false hit |

So at `-50dB` a picture in which only a very small item moves (a clock or a ticker dot on a still slate) counts as frozen. The trial should count these.

## Not covered

- Real broadcast pictures, H.264 4:2:2 contribution feeds, multi-program and encrypted streams.
- Fed from a pipe by the receiver, several detectors at once, and effect on receiver lag or packet drops (4B trial).
- Long runs (the 24 h no-false-alarm check of the release).

Scripts: `tests/r2_4/content-cost/`.
