# Cycle 26 implementation note: MPTS in the PQ tool

Design: `docs/cycle26-pq-mpts.md`. Branch `worktree-agent-a8a50031a82793226` (base 063cff6). Open questions as decided
by the user: Q1 refuse with 400 listing the services; Q2 preselect the first service that is not the reference's;
Q3 report bitrate = selected program total (video-only rate kept in the result).

## What changed

| Area | Files | Notes |
|---|---|---|
| Discovery, selection, helpers | `src/streamscope/mpts.py` (new) | `ffprobe_programs`, `probe_raw` (default window, deep only when a TS video has no size), `programs`, `resolve`, `map_spec`, `select_spec`, `filter_pad`, `pid_bytes`, `label`. `programs[].pids` (all elementary PIDs of the PMT) is an additive extra used for the program bitrate and the "PID is in service" checks |
| Probe, submit | `pq_jobs.py` | `probe()` uses `mpts.probe_raw`; adds `streams[].pid/program`, `mpts`, `probe`, `programs`, `audio`. `_side` calls `mpts.resolve` and stores `selection` only for MPTS or when the client sent program/video_pid/audio_pid. `csv_name` (`-s<id>` / `-pid<pid>`), `_summary_line` (`service`) |
| Worker | `pq.py`, `framealign.py` | `side["map"]` (`0:i:<pid>` only when a selection exists) used by `scan_type`, `_decoder`, `framealign.signatures(map_spec=)`. Signature/index/proxy cache keys unchanged. `describe` adds `selection`, `program_bitrate_kbps`, `video_bitrate_kbps` (MPTS only), warning for `video_choice` |
| Frames | `media.py` | TS slices and the frame viewer map by PID (`_Decoder`, `_extract_frame`, `compare_metrics` pads), `build_frame_index` and HDR sampling `-select_streams i:<pid>`, proxy `-map` by PID when the file has several programs, `probe()` deep fallback, frame folder key gets `map-pid` for TS (D10) |
| Reports | `pq_report.py` | names carry the service label, groups keyed by (reference path, stream), metadata de-dupe by (side, path, stream), `bitrate_kbps` = program rate, Format column adds service / PIDs / video rate, "Services compared" line in Method |
| UI | `static/app.js` (PQ section only), `static/index.html` (`#pq-step-1` only) | service select + audio PID (label only) + PID select for the reference and every encode, `+ another service of this file`, the MPTS reference listed as an encode (badge "same file as the reference"), preselect of the first other service (follows the reference's service until the user chooses), same-stream warning, submit blocked until every MPTS side has a service, `pqSideName` appends `service 202 · Enc` everywhere (list, viewer, report picker, set names, search), re-run echoes `selection`, append restores the service. No CSS change |
| pq-service | `README.md` (API table), `tests/test_mpts.py` | code is the baseline; no source change |
| media-inspector / media-batch | `tests/test_mpts.py` | PID decode by index/frame, frame folder token, deep-probe frame index |

Entry keys of `PQ.selected`: the first entry of a file keeps the path as key (so the library and picker code that tests
`PQ.selected.has(path)` is unchanged, now through `pqPicked`), more services of the same file use `path#svc<n>`.
A NUL separator, as in the design, does not survive an HTML attribute, hence `#svc`.

## Behaviour checks (all local, FFmpeg 9.0.2)

- SPTS golden: ref.ts vs enc.ts through `PqJobs` on the pre-cycle tree (git HEAD) and on this tree. Job doc and
  `result.json` (minus `created/started/finished/id/batch/progress/threads`) are byte-identical, no `selection` key;
  the old probe keys are equal and `pid`/`program` are only added to `streams`.
- Same-file job 101 -> 202 equals the job on the two SPTS remuxes picture for picture (VMAF max abs difference 0.0,
  same pair count and offset); 9.8 s versus 9.9 s.
- A slice with another PMT order (reordered.ts): old code fails to decode (`Invalid argument`), new code returns the
  960x540 picture of PID 0x201.
- Real-browser run against the monolith (`tests/cycle24/ui/run_local.py`): MPTS reference shows the Service select and
  blocks submit until chosen, the reference file is offered as an encode, the second service entry preselects/warns,
  both jobs complete, rows read `mux · service 202 · Enc`, the viewer header and chart legend carry the labels.

## For the main session

1. **Versions to bump** (design section 10): monolith 0.18.0 (`pyproject.toml`), legacy-core 0.18.0, web-ui 1.5.0
   (cycle 25 also bumps these: assign in merge order), pq-service 1.3.0, media-inspector 1.3.0, media-batch 1.2.1.
2. **BASELINE** commit, then move `services/{legacy-core,web-ui,pq-service,media-inspector,media-batch}/prepare-context.sh`.
3. **media-inspector digest pins** (`services/media-inspector/tests/test_identity.py`, `BASELINE_DIGESTS`) fail on the
   new baseline for exactly two originals, as the design predicts. Update them with the baseline commit:
   `media.probe` 66d846cb... -> `7d4c7f8b03aef3d931535afd3f91efdb58904e814b6b4cf4083ab8d517ab8338`,
   `ProxyManager._build` 7511e3bb... -> `86c9fb424243f8a6d644b9208ddb33a9e67a8abb7d19cba423fe4a2ee2bb6630`
   (reviewed: the service reuses both unchanged; `proxy_key` copy is unaffected because no key changed). This was not
   edited here because the edit of a digest pin was refused by the permission guard.
4. T12 (cluster): MPTS job time vs the SPTS pair (local: 1.0x), PQ viewer thumbnails per side, PDF with `service 202`.
5. Merge notes for cycle 25: app.js edits are inside the PQ section (helpers next to `pqSideName`, `renderPqOutputs`
   .. `pqReferenceChanged`, `pqRerun`, `pqAppend`); index.html only `#pq-step-1`; `media.py` touches `probe`,
   `build_frame_index`, `_hdr_frames`, `_frame_cache_dir`, `_Decoder`, `_extract_frame`, `compare_metrics`, `ProxyManager._build`.
