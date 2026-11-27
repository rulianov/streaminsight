# Cycle 26: MPTS support in the picture-quality (PQ) tool

Status: design only (architect). No code changed. Baseline `main` 063cff6 (monolith 0.17.3, legacy-core 0.17.3,
web-ui 1.4.2, pq-service / media-inspector / media-batch 1.2.0 on BASELINE a605732).
The lab server and the cluster were not touched. Behaviour was checked locally with FFmpeg 9.0.2 (the same version
`si-media-base` builds, `services/si-media-base/Dockerfile` `FFMPEG_VERSION=9.0.2`) on synthetic files in the
scratchpad. Section 1.3 lists the results.

User request (verbatim): "also add support of MPTS for PQ tool. if both encoder and reference are in the same MPTS. I
should be able to choose PIDs or service ID. ask Architect for best solution and make a change and deploy to the lab"

Scope: the reference and the output can each come from any program (service) of a multi-program transport stream
(MPTS). They can be in the same file or in different files, and either or both files can be MPTS. Each side is chosen
by service_id or by an explicit video PID, with an optional audio PID. SPTS and non-TS behaviour stays exactly the same.

---

## 1. Findings (code as of 063cff6)

### 1.1 How PQ picks a stream today

- The whole pipeline keys on the **ffprobe stream index** (`stream`). The job side is `{path, name, stream, scan, meta?}`
  (`pq_jobs.PqJobs._side`). In the result it is `result.<side>.index` (`pq.run` `describe`).
- `pq_jobs.probe()` (l.60) runs `ffprobe -show_entries stream=...` with no programs and no PIDs. It keeps only video
  streams that have a width and height. It returns `{path, name, format, duration, streams:[video]}`.
  `/api/pq/probe` returns this as is, in both the monolith (`app.py` l.348) and pq-service (`Catalog.probe = PqJobs.probe`).
- With no `stream`, `_side` silently takes `info["streams"][0]`.
- Every decode selects the stream with `-map 0:<index>`:
  - `pq.scan_type` (idet, 500 pictures)
  - `pq._decoder` (scoring decoders)
  - `framealign.signatures` l.157 (grey signatures)
  - `media.build_frame_index` (`ffprobe -select_streams <index>`)
  - `media._Decoder` l.1275 (frame viewer, **TS byte slice on stdin**)
  - `media._extract_frame` l.1691 (slice)
  - `media.compare_metrics` (`[0:<index>]` on slices)
  - `media.ProxyManager._build` (whole file, plus the first audio of the same program)
- PQ is video-only (`-an` everywhere). Audio is not scored.
- `media.probe()` (Inspector, `/api/media/info`) already runs `-show_programs`. It returns `pid` and `program` per
  stream. Nothing in PQ uses it.
- Caches already carry the stream index:
  - `index/<_index_key(path, stream)>`
  - `align/<_file_key(path, stream, SIG_VERSION, ...)>`
  - `proxy/<_file_key(path, stream, ...)>`
  - `frames/<_file_key(path, index.stream.index, ...)>`
  - `media-jobs` identity
- The cache catalog (`cachectl`) records `source` = file path. `keys_for_source(path)` returns every entry of the
  file, whatever the stream.

### 1.2 What already "works" for an MPTS, and what is broken

The current UI has a "Video stream" select (by index) for both sides. The API accepts any index. So an MPTS can
partly be compared today, but:

1. **Wrong pictures in the frame viewer, PQ pair thumbnails, report thumbnails and the Inspector (bug, all MPTS).**
   The TS frame paths feed a *byte slice* of the file to FFmpeg and map `0:<index of the whole file>`. FFmpeg numbers
   TS streams in the order it parses their PMTs. A slice that meets the PMTs in another order numbers them
   differently, so the wrong program is decoded. This was reproduced (section 1.3, test B). Mapping by PID
   (`-map 0:i:<pid>`) is always correct.
2. **Programs vanish from the probe on real captures.** On a mid-GOP cut of a dense MPTS, the default ffprobe
   (`probesize` 5 MB) returns every video stream with `width=0`. `pq_jobs.probe` then drops them all ("has no video
   stream"). With `-probesize 50M -analyzeduration 30000000` all of them are found (test C). FFmpeg itself still
   decodes the stream with the default probe once a keyframe arrives (test C), so only the *probes* need the larger
   window.
3. **Stream index order is not program order.** In test C the indices were 0x100, 0x104, 0x105, 0x101, ... They follow
   PES discovery order, so an index is meaningless to a user.
4. The UI cannot use the reference file as an output (it is filtered out of the candidates and `togglePqOutput`
   refuses it). It also cannot add two programs of one output file, because `PQ.selected` is keyed by path.
5. Reports: `bitrate_kbps` = file size / duration. That is the whole multiplex for an MPTS. Reports also group by
   reference *path*, de-duplicate the metadata table by *path*, and name sides by file title or stem. Two services
   of one file therefore merge or get the same name. `csv_name` collides too.
6. An MPTS with nothing selected takes stream index 0. That is often not the service the user means.

### 1.3 Local experiments (FFmpeg 9.0.2, scratchpad only)

| Test | File | Result |
|---|---|---|
| A | 2-program MPTS (svc 101 "Ref" 1280x720 PID 0x101 + AAC 0x102; svc 202 "Enc" 640x360 PID 0x201 + AAC 0x202) | `ffprobe -show_programs` gives `program_id` (= service_id), `pmt_pid`, `pcr_pid`, `tag:service_name`, `tag:service_provider` (from the SDT), and per stream `index` and `id` (= PID). |
| B | 2 MB slice of A in which PMT 0x1000 is missing after the first PAT (as in broadcast muxes, where PMTs are not adjacent) | The slice numbers 0x201 as index 0 and 0x101 as index 2. `-map 0:2` decodes **1280x720 (wrong program)**. `-map 0:i:0x201`, `-map 0:i:513` and `-filter_complex "[0:i:513]..."` decode 640x360 (correct). `ffprobe -select_streams i:513` works. |
| C | 6 x 1080p25 x264 at 12 Mb/s, muxrate 80 Mb/s, GOP 3 s, cut at 15 MB (mid-GOP) | Default ffprobe: all 6 video streams `width=0`. With `-probesize 50M -analyzeduration 30000000`: all 1920. `ffmpeg -i cut.ts -map 0:i:0x103` with the default probe decodes 1920x1080. |
| D | Decode one program of C's 100 MB source vs a remuxed SPTS of that program (signature-like 64x36 grey chain, 2 threads) | 0.47 s vs 0.34 s. The demux overhead of an MPTS is small next to decoding, and FFmpeg discards packets of unmapped PIDs. Remuxing that program took 0.15 s and 13 MB. |

---

## 2. Decisions

| # | Decision | Why | Rejected alternative |
|---|---|---|---|
| D1 | **The selection resolves to the existing `stream` index at submit time.** `stream` stays the internal identity and cache key. A new `selection` object records what the user chose (service, PIDs) for display, validation and re-runs. | The index is deterministic for (path, size, mtime, decoder revision), and all of those are already key parts. No cache key, catalog row, pin or `keys_for_source` logic changes for signatures, indexes or proxies. Old jobs and caches stay valid. | Re-keying everything by PID: it would orphan every existing cache entry and change every key and job doc for SPTS. |
| D2 | **For MPEG-TS, select streams by PID (`0:i:<pid>`) wherever FFmpeg reads a byte slice, and wherever a side has a `selection`.** Whole-file SPTS decodes keep `-map 0:<index>`, so their command lines stay byte-identical. | Slices: bug fix (finding 1, test B). MPTS whole-file decodes: they no longer depend on the probe and the decoder numbering streams the same way, now that probes may use a larger window (D4). | PID mapping everywhere: correct, but it changes SPTS command lines for no gain. |
| D3 | **Discovery reuses ffprobe `-show_programs`, not `psi.py` / `analyzer.py`.** Service names and providers come from the SDT through libavformat. | It is one process call that is already used by `media.probe`. It keeps this cycle out of the files cycle 25 changes. FFmpeg is the component that decodes, so its view of programs is the one that matters. | Own PSI parse with `psi.parse_pat/pmt/sdt`: it would duplicate the analyzer, and its stream identities would have to be matched back to FFmpeg's. |
| D4 | **Deep probe on demand.** Probe with the defaults first. Only if the container is `mpegts` and a video stream has no width/height, probe again with `-probesize 50M -analyzeduration 30000000`, and mark the probe `"deep"`. | SPTS files that probe fine run exactly the same commands as before. It fixes finding 2. The cost is about 50 MB of extra read, once per (path, size, mtime) (probes are memoised in `PqJobs.probes`). | Always probing deep: it changes SPTS behaviour and costs I/O on every probe. |
| D5 | **No remux to an SPTS proxy.** Decode the selected PID directly from the MPTS. | Test D: the demux overhead is about 0.1 s per 100 MB. A remux would write a full copy of each selected program into the cache (GBs per capture) on a single node with an 80 %-full disk. That copy would need its own catalog class, leases and pins under the cycle 24 cleaner. It would also break "frames are fetched from the source file by PTS" (cycle 21). The page cache serves the repeated whole-file reads (scan, signatures, scoring). Revisit only if a cluster test shows NFS throughput is the bottleneck; acceptance test T12 measures this. | Remux into `cache/mpts/<key>.ts` (cost above). |
| D6 | **An MPTS with nothing selected is refused (HTTP 400) when more than one program carries video.** The message lists the services. If exactly one program has video (TV + radio services), that program is taken automatically and recorded as `mode: "auto"`. Non-TS files and SPTS keep "first video stream". | Silently picking index 0 in an MPTS compares the wrong service without any visible sign. The UI always sends a selection, so only API clients that omit it on an MPTS see the change, and they get a useful message. | Pick the first program: it is backward compatible to the letter, but it is the wrong default for this feature. (Open question Q1.) |
| D7 | **`selection` is added to the job doc and result only for MPTS files, or when the client sent `program` / `video_pid` / `audio_pid`.** | SPTS job docs and result JSON stay byte-identical (golden test T2). | Always adding it: it would change every SPTS document. |
| D8 | **`audio_pid` is accepted, validated and recorded, but not used for scoring.** | PQ is video-only. Recording the audio PID labels the compared service fully and leaves room for a later audio metric. The PQ viewer proxy keeps "first audio of the same program". | Audio PQ: out of scope (section 9). |
| D9 | **Bitrate of an MPTS side = bytes of the selected program's PIDs** (PMT PID, every elementary PID in that PMT, and the PCR PID if separate), counted with a numpy pass over 188/192/204-byte packets. The video PID alone is also given. | The ladder charts (VMAF vs bitrate) would otherwise plot the multiplex rate. | The frame-index sizes give the video only and need an index build. Analyzer per-PID rates are another subsystem and overlap with cycle 25. |
| D10 | **The frame-folder cache key changes for TS only** (adds the token `map-pid`). Signature, index, proxy, HDR and media-jobs keys do not change. | Frame folders cached before this cycle may hold wrong pictures for MPTS (finding 1), and an old entry cannot tell whether it was affected. Frames are a cheap LRU class: the old folders are never touched again and age out under the cycle 24 cleaner. | Scoping the change to MPTS only: this cannot be decided from old cached indexes. |

Single-source note: the FFmpeg stream specifier `i:<stream_id>` (PID for MPEG-TS) is documented in the FFmpeg manual,
section "Stream specifiers" (https://ffmpeg.org/ffmpeg.html#Stream-specifiers). It was verified locally on 9.0.2
(test B), which is the version in every image. `-probesize` / `-analyzeduration` (the latter in microseconds) are in
https://ffmpeg.org/ffmpeg-formats.html#Format-Options. No other web source was needed.

---

## 3. Discovery: `GET /api/pq/probe?path=` (extended, additive)

Implemented once in `pq_jobs.probe()`, so the monolith and pq-service (`Catalog.probe`) both get it from the baseline.
All new logic goes in a **new module `src/streamscope/mpts.py`**. `pq_jobs.probe` calls it.

### 3.1 Response

Existing fields are unchanged. `streams` is still the video-only list with the same keys. New keys are marked (new).

```json
{
  "path": "/data/pq/references/mux.ts", "name": "mux.ts", "format": "mpegts", "duration": 600.0,
  "streams": [
    {"index": 0, "codec": "h264", "width": 1920, "height": 1080, "...": "existing keys",
     "pid": 257, "program": 101}
  ],
  "mpts": true,
  "probe": "default",
  "programs": [
    {"service_id": 101, "name": "Ref", "provider": "FFmpeg", "pmt_pid": 4096, "pcr_pid": 257,
     "video": [{"index": 0, "pid": 257, "codec": "h264", "width": 1920, "height": 1080, "fps": 25.0,
                "field_order": "progressive", "bit_depth": 8}],
     "audio": [{"index": 1, "pid": 258, "codec": "aac", "language": "eng", "channels": 2}]},
    {"service_id": 303, "name": "Radio", "provider": "FFmpeg", "pmt_pid": 4098, "pcr_pid": 769,
     "video": [], "audio": [{"index": 4, "pid": 769, "codec": "mp2", "language": null, "channels": 2}]}
  ],
  "audio": [{"index": 1, "pid": 258, "program": 101, "codec": "aac", "language": "eng", "channels": 2}]
}
```

- `pid` (new, per video stream): integer from ffprobe `id` (hex string `0x101` → 257), or `null` outside TS.
  `program`: the `program_id` of the first program that lists the stream, or `null`.
- `mpts` (new): `format` is `mpegts` **and** `len(programs) > 1`.
- `probe` (new): `"default"` or `"deep"` (D4).
- `programs` (new): in PAT order (ffprobe order). It is `[]` for non-TS files. `name` / `provider` are `null` when there
  is no SDT. `video` / `audio` are in PMT order. A PID shared by two programs appears in both.
- `audio` (new): every audio stream in the file (index, pid, program, codec, language, channels).
- Errors are unchanged (`ValueError` → 400 `{"error": ...}`).

### 3.2 `mpts.py` functions (new)

```python
DEEP_PROBE_ARGS = ["-probesize", "50M", "-analyzeduration", "30000000"]

def ffprobe_programs(path: Path, deep: bool) -> dict      # one ffprobe call: -show_programs -show_streams
                                                          #   -show_format (+ DEEP_PROBE_ARGS); raw JSON
def parse_pid(value) -> int | None                        # "0x101" -> 257; int passes; else None
def programs(raw: dict) -> list[dict]                     # section 3.1 "programs"
def resolve(info: dict, data: dict, label: str) -> tuple[int, dict | None]   # section 4; (stream index, selection)
def map_spec(side_or_stream: dict, container_ts: bool) -> str   # "0:i:<pid>" or "0:<index>" (D2)
def select_spec(...) -> str                               # "i:<pid>" or "<index>" for ffprobe -select_streams
def pid_bytes(path: Path, pids: set[int]) -> dict[int, int]   # D9; numpy, 188/192/204 detection, 8 MB chunks
def label(selection: dict | None) -> str                  # 'service 202 "Enc"' / 'video PID 0x0201' / ''
```

`pq_jobs.probe(path)` becomes:
1. Run `mpts.ffprobe_programs(path, deep=False)` (it replaces the current `-show_entries` call). Its output is a
   superset, and the video-stream fields are derived exactly as today.
2. If `format_name` is `mpegts` and any video stream has width or height 0 or missing, run it again with `deep=True`.
3. Build `streams` (same filter as today, plus `pid` / `program`), `programs`, `audio`, `mpts` and `probe`.

`media.probe()` (Inspector) gets the same deep-probe fallback (same helper), so the frame index and proxies see the
streams too. Its output gains nothing else.

---

## 4. Selection model

### 4.1 Request fields per side (`reference` and each `outputs[i]` of `POST /api/pq/jobs`)

| Field | Type | Meaning |
|---|---|---|
| `path` | string | as today |
| `stream` | int, optional | ffprobe index (as today) |
| `program` | int 1..65535, optional (new) | service_id / program_number |
| `video_pid` | int 16..8190, optional (new) | explicit video PID |
| `audio_pid` | int 16..8190, optional (new) | label only (D8) |
| `selection` | object, optional (new, input only) | a previous job's `selection` echoed back (re-run). Its `video_pid` is used only when none of `program` / `video_pid` / `stream` is given. |
| `scan`, `meta` | | as today |

Integers must be JSON integers (`type(x) is int`, as `stream` today). Strings like `"0x101"` are refused, because the
UI converts them.

### 4.2 Resolution (`mpts.resolve`, called from `PqJobs._side` after `self.probe(path)`)

Precedence is `video_pid` > `program` > `stream` > automatic.
1. **`video_pid`**: it must be a PID of a video stream in `streams` (not dropped as dimensionless). If `program` is
   also given, the PID must be listed in that program. If `stream` is also given, it must be that stream's index.
   → `mode: "pid"`.
2. **`program`**: the service must exist and must have at least one video stream. The first video stream in PMT
   order is used. If there are more than one, `selection.video_choice = "first of N"` is recorded and the result
   gets a warning. If `stream` is also given, it must belong to the program. → `mode: "program"`.
3. **`stream`** only: as today. On an MPTS, `selection` is still recorded with the stream's program and PID
   (`mode: "stream"`), because that is what old UIs and re-runs send.
4. **Nothing**: on a non-TS file or an SPTS, take the first video stream as today, with no `selection`. On an MPTS
   where exactly one program has video, take it (`mode: "auto"`). On an MPTS where several programs have video, refuse
   (D6).
5. **`audio_pid`**: it must be an audio stream in the file. If the resolved video stream has a program, the audio
   PID must be listed in that program.

### 4.3 Error messages (exact; `ValueError` → 400)

- `mux.ts carries 3 services with video: 101 "Ref" (h264 1920x1080), 202 "Enc" (h264 960x540), 404 (hevc 1280x720); choose the reference service or video PID`
  The word "reference" is replaced by "output" for the other side. At most 12 services are listed, then `and N more`.
- `mux.ts has no service 505`
- `service 303 "Radio" in mux.ts has no video stream`
- `PID 258 (0x0102) in mux.ts is not a video stream`
- `mux.ts has no PID 999 (0x03E7)`
- `PID 513 (0x0201) is not in service 101 of mux.ts`
- `audio PID 513 (0x0201) in mux.ts is not an audio stream`
- `audio PID 770 (0x0302) is not in service 101 of mux.ts`
- `stream #2 is not video PID 257 (0x0101) of mux.ts` (conflict between `stream` and `video_pid` / `program`)
- `program must be a whole number from 1 to 65535`; `video_pid must be a whole number from 16 to 8190`; the same for
  `audio_pid`.
- On a non-TS file, `program` / `video_pid` / `audio_pid` → `mux.mp4 is not an MPEG transport stream: choose a stream instead`.

### 4.4 Stored job side (`pq-jobs/<id>.meta.json`, pq-service `jobs.doc` jsonb: no migration)

```json
"output": {"path": ".../mux.ts", "name": "mux.ts", "stream": 2, "scan": "auto", "meta": {"...": "..."},
           "selection": {"mode": "program", "service_id": 202, "service_name": "Enc", "provider": "FFmpeg",
                         "pmt_pid": 4097, "pcr_pid": 513, "video_pid": 513, "audio_pid": 514,
                         "programs": 2, "video_choice": null}}
```

`selection` is present only per D7. Readers must treat it as optional, and old jobs have none. Same file on both sides
with different services is allowed. Same file **and** same stream on both sides is allowed too (identity checks are a
legitimate sanity test, and `tests/test_pq.py::test_identity_scores_near_perfect` relies on it), and the UI warns
(section 7).

---

## 5. Where the selection flows

| Stage | File / function | Change |
|---|---|---|
| Validate + resolve | `pq_jobs.PqJobs._side` | Call `mpts.resolve` and store `stream` plus optional `selection`. Inherited by pq-service `_Submission._side`. |
| Worker side | `pq._side(spec)` | Copy `spec.get("selection")` into the side. Set `side["map"] = mpts.map_spec(...)`: `0:i:<pid>` when `selection` is present and the format is mpegts, else `0:<index>`. Look up the stream by index as today (the index came from the same deep/default probe rule, because `pq_jobs.probe` is memoised per (path, size, mtime) and the worker re-probes with the same rule). |
| Scan detection | `pq.scan_type` | Use `side["map"]` instead of `f"0:{stream['index']}"`. |
| Signatures | `pq.signatures` → `framealign.signatures(path, stream, ..., map_spec=None)` (new kw) | Use `-map map_spec or f"0:{stream}"`. **Key unchanged**: `_file_key(path, stream, SIG_VERSION, ...)`. The index already identifies the stream (D1). |
| Scoring decoders | `pq._decoder` | Use `side["map"]`. |
| Alignment | `pq.align` / `framealign.align` | No change. It uses the selected PID's own PTS (section 6). |
| Result | `pq.run` `describe` | Add `"selection"` (when present), plus `"program_bitrate_kbps"` and `"video_bitrate_kbps"` (MPTS only, from `mpts.pid_bytes` over the whole file × 8 ÷ format `duration` ÷ 1000, i.e. the same denominator `pq_report` uses for SPTS today). Warning when `video_choice` is set. SPTS result keys are unchanged. |
| Summary line | `pq_jobs._summary_line` | Add `"service": mpts.label(output.selection)` only when present. |
| CSV name | `pq_jobs.csv_name` | When a side has `selection.service_id`, the label gets `-s<service_id>` (`vmaf-mux-s202-vs-mux-s101.csv`); with only a PID, `-pid<pid>`. SPTS names are unchanged. |
| Frame index | `media.build_frame_index` | `-select_streams mpts.select_spec(video, ts)`: `i:<pid>` for TS with an int pid, else the index. **Index key unchanged.** |
| Frame viewer / pair thumbnails | `media._Decoder` (l.1275), `media._extract_frame` (l.1691), `media.compare_metrics` (`[0:i:<pid>]`) | **Always** `0:i:<pid>` for a TS index whose `stream.pid` is an int (bug fix, D2). |
| Frame cache folders | `media._frame_cache_dir` | For TS: `_file_key(path, index["stream"]["index"], version, _decoder_revision(), fmt, deint, parity, "map-pid")`. Non-TS: unchanged (D10). |
| Proxy (PQ viewer playback) | `media.ProxyManager._build` | `-map` through `mpts.map_spec` for the video and for `program_audio`. **Key unchanged.** The audio stays the first audio of the video's program. |
| HDR side data | `media._hdr_frames` | `-select_streams` through `select_spec` for TS. Key unchanged. |
| pq_frames (pairs) | `pq_frames.pair` / `_remote` | No change: it passes `path` + `stream` (index) to `/api/media/index` and `/api/media/frame`. These are now PID-correct inside media-inspector. |
| Reports | `pq_report.build_model` | (a) `name` += ` · ` + `mpts.label(sel)` for a side with `selection`, and the same for `reference.name`. (b) `groups` key `(ref_path, ref_stream)` instead of `ref_path`. (c) Metadata table de-dupe key `(side, path, stream)`. (d) `bitrate_kbps` = `side.program_bitrate_kbps` when present. (e) "Format" column (`_format`) appends `service 202 "Enc" · video PID 513 (0x0201) · audio PID 514`. (f) A new note line in the "Method" section when any side is MPTS: "Services compared: ...". PDF, HTML, XLSX and CSV take everything from the model. |
| Job list / delete / in-use / relocate | `PqJobs.list/delete/in_use/relocate`, pq-service store SQL | No change. They are path-based, which is correct (a file is in use if any of its programs is). |
| Dedupe / idempotency | none exists (each POST creates jobs) | No change. A job's identity is its id. Two jobs that differ only by service are distinct by construction. |
| Cache catalog, pins, cleaner | `cachectl` | No schema change. Pins come from the job's leases (`holder pq:<id>`), so only the keys that job read are pinned. `keys_for_source(path)` returns the entries of every program of the file. That is right for "source deleted / changed" orphaning and for manual pin-by-source. Admin > Maintenance lists an MPTS source once per cached stream; that is acceptable. |

---

## 6. Timing in an MPTS

- **Each side is timed by its own PID.** `framealign.signatures` reads `showinfo pts_time` of the decoded pictures of
  the mapped stream, with `-copyts` (raw PTS / 90000, with no file-level start offset subtracted).
  `monotonic_timeline` rebases PTS resets and wraps per side. `pq.run` rebases `t` / `ref_t` to each side's own first
  picture. The frame index uses the selected stream's ffprobe PTS. `frame_at_time` matches on that stream's 90 kHz
  PTS. So the two services of one MPTS may have unrelated PTS bases, PCR PIDs and start offsets, and alignment is
  unaffected: it is content-based (framealign), and offsets are reported per side.
- **PCR is not used by PQ**, and it is not needed. Recorded `pcr_pid` is informational.
- `format.duration` (the multiplex) is used only for progress estimates and the bitrate denominator. Programs that
  start late in a capture are scored only where they overlap.
- **Efficiency:** each decode demuxes the whole file (unavoidable without a remux), but FFmpeg drops packets of
  unmapped PIDs before decoding. Measured overhead: about 35 % of decode time on very light ultrafast x264 at 6
  programs (test D). On real 1080i/2160p decode loads it will be much less. A same-file comparison reads the file
  twice per pass (reference decoder and output decoder). On the single node they run concurrently over the same
  page-cached blocks. No remux (D5).

---

## 7. UI (`static/app.js` PQ section l.~8050-9000, `index.html` `#pq-form` l.~1426-1450, `styles.css`)

### 7.1 Reference (step 1)

- After a file is picked and probed: if `info.mpts`, show a new **Service** select `#pq-ref-service` (required) under
  the file select. It is visible and not inside Advanced. The first option is "Choose the service…". The other
  options read `101 · Ref · h264 1920×1080p 25 fps` (no video: shown disabled, `303 · Radio · audio only`).
- `#pq-ref-info` reads: `MPTS · 3 services · choose the reference service` and, once chosen,
  `service 101 "Ref" · video PID 257 (0x0101) · h264 1920×1080p …`.
- Advanced (renamed **"Advanced: PIDs and scan"** when MPTS) has:
  - `#pq-ref-stream`, relabelled **Video PID** for TS. Options read `PID 257 (0x0101) · service 101 · h264 1920×1080 …`
    (index-based labels stay for non-TS). Choosing a PID updates the service select.
  - A new **Audio PID (label only)** select `#pq-ref-audio`: "—" plus the audio streams of the chosen service.
- SPTS / non-TS: no visible change.
- Step 1 is "done" only when an MPTS has a service or PID chosen. The text reads
  `Step 1: choose which service of mux.ts is the reference.`

### 7.2 Encodes (step 2)

- `PQ.selected` becomes `Map<entryKey, item>`, with `entryKey = path + '\u0000' + n` and
  `item = {path, stream, program, video_pid, audio_pid, scan, info, adv}`.
- Ticking a file adds one entry. Unticking removes every entry of that path.
- The **reference file is listed** among the candidates when its probe says `mpts`. Its label reads
  `mux.ts (same file as the reference)`. `togglePqOutput` no longer refuses it then. For an SPTS reference the old
  toast stays.
- Each MPTS entry shows a required **Service** select (same option format) and a `+ another service of this file`
  button (it adds an entry for the same path). Advanced adds Video PID and Audio PID, as for the reference.
- **Same-file convenience:** when the reference file is MPTS and an entry has the same path, the entry is badged
  `same file as reference`. The service select preselects the first video service that is not the reference's.
  This is the only automatic choice, and it is visible. Same path and same PID → inline warning
  `Same stream as the reference: scores will be near-perfect` (not blocked).
- Submit stays disabled while an MPTS entry has no service. The estimate line reads
  `Choose the service for 2 encodes.`
- Probe errors: unchanged toast. For a `deep` probe, a small note: `(probed deeply: the file starts mid-GOP)`.

### 7.3 Submit, re-run, append

- The body per side is `{path, stream, scan, meta, program?, video_pid?, audio_pid?}`. `program` is sent when chosen
  in the service select, `video_pid` when chosen in Advanced. `stream` is always sent (the index of the resolved
  stream), as today.
- `pqRerun` adds `selection: x.selection`, `program: x.selection?.service_id` and `video_pid: x.selection?.video_pid`
  when present.
- `pqAppend` restores the reference service / PID after `pqSetReference`.

### 7.4 Job list, viewer, reports picker

- In the encode cell, after the file name: `<span class="pq-svc">service 202 · Enc</span>` (`mpts.label` equivalent in
  JS: `pqSelLabel(side)`). Same for the reference column / set header.
- The search filter includes service names and IDs.
- The PQ viewer header shows `pqSelLabel` for both sides.
- The report picker list shows the label after the encode name.
- 400 messages from the API are shown as is (they list the services).

---

## 8. API summary and compatibility

| Endpoint | Change | Compatibility |
|---|---|---|
| `GET /api/pq/probe` | Additive: `streams[].pid/program`, `mpts`, `probe`, `programs`, `audio` | Old clients ignore the new keys. For SPTS files that probe fine, the old keys are byte-identical. |
| `POST /api/pq/jobs` | New optional side fields `program`, `video_pid`, `audio_pid`, `selection` | Old bodies behave as before on SPTS and non-TS. On an MPTS with several video services and **no** `stream`, the body is now refused (D6, Q1). |
| `GET /api/pq/jobs`, `/{id}` | Sides may carry `selection`. Results may carry `selection` / `*_bitrate_kbps`. `summary.service` | Additive. Old docs have none. |
| `GET /api/pq/jobs/{id}/csv` | File name gets `-s<id>` / `-pid<pid>` for MPTS sides | Columns unchanged |
| `/api/pq/reports*` | Model labels and bitrate (section 5) | Template schema unchanged |
| `/api/media/index`, `/api/media/frame`, `/api/media/metrics`, `/api/media/proxy` (media-inspector + monolith) | None in shape; TS slices now map by PID | Bug fix |

pq-service has no OpenAPI file in the repo (`services/pq-service/api/` does not exist). Its routes mirror the monolith
(`api.py` docstring). The README's API section gets the same table. Rule for both: **only additive response keys;
new request keys optional; an unknown request key is ignored (as today).**

---

## 9. NOT doing

- Audio PQ (loudness, PEAQ/ViSQOL), or using `audio_pid` for anything but labels.
- A remux / SPTS cache (D5).
- Own PSI parsing for PQ, and any edits to `psi.py` / `analyzer.py` (D3).
- Selecting PIDs in the Video Inspector UI. Its backend fixes (PID slices, deep probe) come for free; a program
  picker there is a separate request.
- Passing the service to the TS Analyzer "TS" button in the PQ job list (it opens the whole file as today).
- Changing signature / index / proxy cache keys, catalog schema or pin semantics.
- Live-source (UDP/SRT) PQ, or PID remapping/filtering at capture time.
- MPTS inside non-TS containers (none exist in practice). MP4/MOV with several video tracks keep "stream" selection.

---

## 10. Containers, versions, BASELINE

The coders do not bump versions; the main session does when merging.

| Image | Why it changes | Suggested version |
|---|---|---|
| legacy-core (monolith wheel) | all of `src/` (pq, pq_jobs, mpts, media, framealign, pq_report, UI) | monolith **0.18.0** (`pyproject.toml`), legacy-core 0.18.0 |
| web-ui | `static/app.js`, `index.html`, `styles.css` | **1.5.0** |
| pq-service | baseline only (probe, `_side`, worker, reports). Service code: README API table, tests | **1.3.0** (chart appVersion) |
| media-inspector | baseline only (PID slices, frame key, deep probe, proxy map) | **1.3.0** |
| media-batch | baseline only (`build_frame_index` deep probe + PID select) | **1.2.1** |
| ts-analysis, others | not affected | none |

**BASELINE:** after the cycle 26 merge, one commit `BASELINE <sha> (monolith 0.18.0)` moves the default `BASELINE` in
`services/{legacy-core,web-ui,pq-service,media-inspector,media-batch}/prepare-context.sh` to that sha. Note that
pq-service, media-inspector and media-batch move from **a605732 (0.17.0)**, so they also pick up the 0.17.1-0.17.3
diffs. Those touch `monitor.py`, `receiver.py` and `app.js` only. `pq_jobs.clean_meta_snapshot` imports
`monitor.clean_media_meta`, so run the pq-service unit tests on the new baseline. probe-worker stays on c21a3af
(it uses none of the changed modules: verify with `git diff c21a3af <sha> --stat -- src/streamscope/receiver.py src/streamscope/monitor.py`).

---

## 11. Ordered task list (one cycle)

Branch `cycle26-pq-mpts`. It touches only `src/streamscope/{mpts.py(new),pq.py,pq_jobs.py,pq_report.py,media.py,framealign.py,static/app.js,static/index.html,static/styles.css}`,
`services/{pq-service,media-inspector,media-batch}/tests/*` (+ pq-service README), `tests/cycle26/`, and
`docs/design/cycle26-*.md`.

Monolith:
1. `mpts.py`: `ffprobe_programs`, `parse_pid`, `programs`, `resolve`, `map_spec`, `select_spec`, `pid_bytes`, `label`
   (section 3.2), with unit tests on canned ffprobe JSON (no FFmpeg needed).
2. `pq_jobs.probe`: switch to `mpts.ffprobe_programs`, add deep-probe fallback and the new keys. `PqJobs._side`: call
   `mpts.resolve`, add the new fields, store `selection` per D7. `_summary_line`, `csv_name`.
3. `pq.py`: `_side` map, `scan_type`, `_decoder`, `signatures` → `framealign.signatures(map_spec=...)`. `describe` adds
   selection and bitrates. Add the `video_choice` warning.
4. `media.py`: deep-probe fallback in `probe()`; PID mapping in `_Decoder`, `_extract_frame`, `compare_metrics`,
   `ProxyManager._build`, `build_frame_index`, `_hdr_frames`; the `_frame_cache_dir` token.
5. `pq_report.build_model` and `_format`: labels, groups, de-dupe key, bitrate, method note.
6. UI (sections 7.1-7.4).
7. `tests/cycle26/`: fixtures and tests (section 12). Run `tests/test_pq.py`, `tests/test_pq_report.py`, `tests/cycle24`
   and `tests/cycle21` for regressions.

Containers:
8. pq-service tests: probe passthrough, submit with `program` / `video_pid` stored in `doc` jsonb, `selection` in
   `list` / `get`, the D6 error through the API, parity with the monolith (T9). README API table.
9. media-inspector tests: `/api/media/frame` on the PMT-reordered fixture returns the right program; frame folder key
   for TS has `map-pid`.
10. media-batch tests: `frame_index` job on the mid-GOP MPTS cut succeeds.
11. Main session: version bumps, BASELINE commit, Kaniko builds, deploy (deployer), cluster tests (tester).

---

## 12. Tests and acceptance

Fixtures (`tests/cycle26/make_mpts.py`; skip with a clear reason when `ffmpeg` / libvmaf is missing; containers have
FFmpeg 9.0.2 with libvmaf):
- **F1 `same.ts`** (12 s): one `testsrc2` source in 2 services. Svc 101 "Ref": 1280x720 x264 crf 16, PIDs
  0x101/0x102. Svc 202 "Enc": the same source scaled to 960x540, x264 crf 32, PIDs 0x201/0x202. Svc 303 "Radio":
  audio only, PID 0x301. Use `-program`, `-streamid` and `-mpegts_service_id`/titles as in test A.
- **F2 `ref.ts` / `enc.ts`**: SPTS remuxes (`-c copy`) of services 101 and 202 of F1.
- **F3 `reordered.ts`**: F1 with the first post-PAT PMT 0x1000 packet removed from a slice (packet edit as in test B).
- **F4 `cut.ts`**: 6 x 1080p25 at 80 Mb/s muxrate, GOP 3 s, cut mid-GOP (test C). Keep it ≤ 60 MB (6 s).
- **F5**: an existing SPTS fixture from `tests/test_pq.py`.

| # | Test | Pass criterion |
|---|---|---|
| T1 | probe F1 | `mpts` true; 3 programs with names Ref/Enc/Radio, pmt/pcr PIDs, video PIDs 257/513, audio lists; `streams` has 2 entries with `pid` / `program`; `probe` "default" |
| T2 | SPTS golden | For F5, the `/api/pq/probe` old keys, the job doc and the `result.json` (minus timing fields `created/started/finished`, `threads`) are byte-identical between 0.17.3 and 0.18.0. No `selection` key. |
| T3 | resolution matrix | Every row of section 4.2 / 4.3 (program, pid, stream, conflicts, unknown service, audio-only service, audio PID as video, PID not in file, audio PID outside service, non-TS with program, D6 refusal listing services, TV+radio auto) |
| T4 | same-file job | ref = F1 svc 101, out = F1 svc 202: completes. `result.reference.selection.service_id == 101`, `result.output.selection.service_id == 202`. VMAF mean in (40, 99). `program_bitrate_kbps` present and below the file rate. |
| T5 | MPTS vs SPTS parity | T4 scores equal the job F2 ref.ts vs enc.ts: per-picture VMAF / PSNR identical within 1e-4, same pair count and offsets |
| T6 | slice PID mapping | `media.extract_frame` on F3 for the 0x201 stream returns 960x540 (on 0.17.3 it returns 1280x720 and the test fails). `compare_metrics` likewise. |
| T7 | deep probe | F4: `pq_jobs.probe` lists 6 video streams with width 1920, `probe` "deep". A PQ job selecting service 4 of F4 against service 1 completes. F5: no `-probesize` in any recorded command (monkeypatched `subprocess.run`). |
| T8 | reports | Two jobs on F1 (101→202, and 101→101 identity): names differ and carry the service labels; one group; metadata table has two rows for F1; `bitrate_kbps` is the program rate; CSV name `vmaf-same-s202-vs-same-s101.csv`; the PDF text contains `service 202` |
| T9 | pq-service parity | The same POST to the monolith and to pq-service yields equal job sides (`selection` included) and equal results for T4 |
| T10 | old docs | A 0.17.3 job doc and result (no `selection`) list, open, re-run and report unchanged |
| T11 | UI (`tests/cycle26/ui`, same harness as `tests/cycle24/ui`) | MPTS reference shows the service select and blocks submit until chosen; the reference file appears as an encode candidate with the badge; the second-service button works; the job list shows `service 202 · Enc`; an SPTS flow is visually unchanged (screenshot diff) |
| T12 (cluster) | lab k3s | Upload F1 (and a real MPTS capture if the user provides one) to PQ references. Run T4 through the gateway and check the PQ viewer thumbnails per side (sizes 1280x720 / 960x540). Generate a PDF report. Record the job time of the MPTS job vs the F2 pair (D5 check: under 1.5x). Rolling update and rollback of pq-service and media-inspector with 0 failed requests (the existing cycle harness). |

---

## 13. Overlap with cycle 25 (PTS/DTS analysis, `docs/design/cycle25-pts-dts-analysis.md`)

- **No shared module by design:** this cycle does not edit `psi.py`, `analyzer.py` or `psi_export.py` (D3).
- **Possible textual overlap:**
  - `static/app.js`, `index.html`, `styles.css`: different sections (PQ form/list vs TS analyzer). Expect clean merges,
    but merge one after the other and re-run both UI suites.
  - `media.py`: if cycle 25 reads PTS/DTS through `build_frame_index` or ffprobe helpers in `media.py`, it touches the
    same function as task 4. Merge cycle 26 second, or rebase whichever is later.
- **Shared tests directory name:** `tests/cycle25/` already exists (`test_trigger_disarm_snapshot.py` from release 1.3).
  This cycle uses `tests/cycle26/` only.
- **Versions:** both cycles bump the monolith and web-ui. The main session assigns the numbers in merge order
  (e.g. 0.18.0 for whichever lands first, 0.18.1 / 0.19.0 next).

---

## 14. Risks

| Risk | Mitigation |
|---|---|
| A deep probe reads 50 MB per new MPTS file over NFS (about 1 s) | Only when the default probe is incomplete; memoised per (path, size, mtime) in `PqJobs.probes` |
| Index order differs between a deep probe and a default-probe decoder | MPTS sides decode by PID (D2). The index is used only as a key, and the key is computed from the same probe rule every time. |
| The `map-pid` frame-folder token re-decodes TS frames once after the upgrade | Frames are on-demand LRU. The old folders age out under the cycle 24 cleaner. |
| `pid_bytes` on a multi-GB file (read about 2 GB/s cached, slower on NFS) | Only MPTS sides; numpy vectorised in 8 MB chunks; counted once per job and stored in the result |
| A PID shared by two services (common audio) | `resolve` checks membership per PMT; FFmpeg creates one stream per PID, so `0:i:<pid>` is unique |
| Re-runs of pre-26 MPTS jobs (index only) | `mode: "stream"` records the service and PID, and the result is the same stream |
| Service names with control characters or odd encodings in the SDT | Cleaned with `pq_jobs._plain`-style filtering (printable, ≤ 120 chars) before they are stored or shown |

---

## 15. Open questions (with recommended defaults)

- **Q1.** An MPTS with several video services and nothing selected through the API: refuse with the list of services
  (recommended, D6), or pick the first program? **Default: refuse.** The UI always selects explicitly, so this only
  affects scripts.
- **Q2.** For a same-file comparison, preselect the first service that is not the reference's (recommended, visible
  in the select), or leave it empty? **Default: preselect.**
- **Q3.** Should the reports' bitrate for an MPTS side be the program total (recommended, D9) or the video PID only?
  **Default: program total** (it matches what an SPTS file size measures). The video-only rate is also in the result
  and is shown in the Format column.
- **Q4.** Deploy target "the lab": the k3s cluster through the normal deployer/tester flow, with the monolith at
  192.0.2.159 not touched (CLAUDE.md). **Default: cluster only.** Updating the read-only lab monolith needs the user's
  explicit go-ahead.
