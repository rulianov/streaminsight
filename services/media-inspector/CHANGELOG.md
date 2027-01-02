# Changelog

## 2.10.0

- Release 2.10.0: P1/P2/P3 now mean only TR 101 290 indicators and everything else is "Other"; missing indicators are monitored; the alarm list, records, CSV and search cover every stored record in the range.

## 2.9.0

- No change in this service; released together with web-ui 2.9.0.

## 2.8.2

- Product release 2.8.2; no change in this service.

## 2.8.1

- Product release 2.8.1; no change in this service.

## 2.8.0

- Product release 2.8.0; no change in this service.

## 2.7.1

- Incident messages: a channel reported late as down now waits for its incident instead of being reported on its own, and a "down" that was sent is always followed by its "restored".
- A channel cannot be linked to itself; releasing an incident is said in the update; the webhook refusal names the mail ports.

## 2.7.0
- No changes of its own; released with the product version.

## 2.6.0
- No changes of its own; released with the product version.

## 2.5.0
- No changes of its own; released with the product version.

## 2.4.0
- No changes of its own; released with the product version.

## 2.3.0
- No changes of its own; released with the product version.

## 2.2.0
- One product version. Includes the shared code of 2.2.0: per-second classification, channel status, alarm texts (draft) and the PTS_error clock fix.

## 2.0.0
- First release under the one product version. Built from the repository's current `src/` (no pinned commit).

## 1.3.3 (cycle 37)
- Playback proxy builds no longer hang: ffmpeg's stderr is read while its progress is read (a full 64 KB stderr pipe on a damaged capture blocked it for good; the half-written temp file then aged past the cache cleaner's 1 h limit and was trashed under the running job), and a build that prints nothing for 10 minutes is stopped and reported as failed. Ships monolith 0.24.1.

## 1.3.2 (cycle 34)
- Fix (cycle 34, `docs/design/cycle34-pq-sync-rootcause.md`): a short, weakly supported lag excursion that returns to the same lag (false 3-picture repeat + drop on 30p-doubled, fine-detail content) is pruned (`framealign._prune_weak_switches`, `EXCURSION_RATIO`). Alignment method string `framealign-v2.1`. Needs monolith baseline 0.22.4.

## 1.3.1 (cycle 27)
- Cycle 27. Rebuilt on the baseline with TS-by-content `resolve_media` (identity pin follows). No behaviour change for existing file types.

## 1.3.0
- Cycle 26: MPTS support (monolith 0.18.0 baseline). Probe lists programs/PIDs; TS frames are decoded by PID. Chart 0.4.0.

## 1.2.0
- Cycle 24: media-cache cleaning (monolith 0.17.0 baseline). Chart 0.3.0.
- Needs the cycle 24 baseline (`streamscope.cachectl`, miss-safe readers): move `BASELINE`. Older baselines: `/v1/cache/*` answers 501.
- Cache owner of `proxy/`, `index/`, `hdr/`: catalog, leases and events in the MI schema (`migrate` adds `cache_*`), one leader-elected cleaner
  (pg_try_advisory_lock) on every API replica, a per-pod frames cleaner (SQLite catalog on the emptyDir, budget min(2 GiB, 0.66 x
  `MI_FRAMES_SIZE_LIMIT`)), owner API `/v1/cache/{usage,plan,clean,pins,leases,settings}` (plans shared through the catalog).
- `/media/proxy/<key>.mp4` opens the MP4 once under a playback lease; a removed proxy answers 404 `{"missing": true}` (monolith parity).
  `POST /api/media/proxy` answers 503 `{"no_space": true}` below the emergency floor. Proxy workers take their build lease in PostgreSQL.
- Decoder revision document: `decode_threads` is the fixed key thread count (`KEY_THREADS`, default 4), so pods share keys.
- Identity pins re-reviewed for `_serve_file`, `probe`, `_decoder_revision`, `ProxyManager.request/.status/._build` (keys unchanged).
- Chart: `cacheManagement.enabled`, `cacheManagement.defaults`; `MI_FRAMES_SIZE_LIMIT` from `frames.sizeLimit`.

## 1.1.1 (chart 0.2.1)
- Tests only: `KillDescendantsTest` skips when signals are refused (default AppArmor profile, `tests/sigprobe.py`).
- Test race fixed: `test_reaped_job_cancels_the_build_and_leaves_the_row_alone` (PostgreSQL) ages and reaps until the row is re-queued.

## 1.1.0 (release 1.2, 2026-11-22)
- Needs a streamscope baseline with cycle 21 (frame API v7, sessions) and cycle 23: move `BASELINE` in prepare-context.sh.
- Frame API changes come with the baseline (`ApiHandler._frame` reused unchanged): `t=`, `field=`, `win=`, `w=` (JPEG
  thumbnails for pq-service reports), index v7 for MP4/MOV/MXF/MKV/Y4M, sequential decoder sessions, cache hits without a
  decode slot. `X-Frame-Info` adds `pts_time`, `field`, `decode_window` ("session" when a session served the picture).
- `proxy_key` copy follows `ProxyManager.request` (`_index_key(..., KEY_INDEX_VERSION)`): proxy keys are unchanged.
- New `MI_PQ_DIR` (default `/var/lib/streamscope/pq`, chart `pqDir`): `resolve_media` serves PQ references and outputs
  (video extensions only) like the monolith. No new mount: the chart already mounts the whole si-media.
- Identity digests re-pinned (`_frame`, `_json`, `_index_key`, `ProxyManager.request`, `resolve_media`, `_media`).
- Cycle 21 inbox fix: `resolve_media` now also serves the PQ inbox; `Handler.inbox = PqMoved(MI_PQ_URL)` gives the
  unchanged `ApiHandler._media` its moved-file fallback (pq-service `GET /v1/moved`), so links to an inbox file that
  was picked up since still open. Chart `pqUrl` (default pq-api); "" turns it off.

## 1.0.2
- Cycle 4 fix (tester, warm p95 gate 1.5x legacy missed at 1.46-1.62x): the in-service affinity hop is cheaper.
  The relay now speaks raw HTTP/1.1 to the owner (prebuilt request bytes, `readline` head parsing instead of
  `http.client`'s email-based parser, `TCP_NODELAY`, keep-alive pool kept); bodies up to 4 MiB are read whole and leave
  with the response head in one write (also for locally served frames: one segment instead of two); the resolved path used
  as the hash key is remembered for 5 s. Unsupported framing (chunked, 1xx) or a truncated body before anything was sent
  falls back to serving locally (`affinity_fallback`). Owner selection, headers, status codes and bodies are unchanged.
- Plain `GET|HEAD /api/media/... HTTP/1.1` request heads are parsed directly instead of with the `email` package (~0.4 ms per
  request on the cluster CPUs, twice per relayed request); every other shape of request still goes through the stdlib parser.
- Relay cache: a replica remembers the frames (`GET /api/media/frame`, 200) it relayed from the owner, in memory, up to
  `MI_RELAY_CACHE_BYTES` (default 128 MiB, 0 = off), keyed by the exact request target and the media file's (size, mtime_ns),
  the identity the owner's own frame cache uses. A repeated frame is answered without the hop with `X-Frame-Info.cached = true`
  and an extra `X-SI-Relay: cache` header (`X-SI-Pod` still names the replica that decoded it). New counter `relay_cache_hit`.
  Nothing is written to the non-owner's frame cache; the owner stays the only place frames are decoded.

## 1.0.1
- Fix (cycle 4 tester): a request with `Expect: 100-continue` (curl sends it for bodies > 1 MiB) crashed the handler thread
  (`AttributeError: _sent` in `end_headers`, called by http.server before `send_response`) and the client got no answer. The
  monolith answers `100 Continue` and then 400 `request body too large`; so does the service now (`test_expect_100_continue_with_an_oversized_body`).

## 1.0.0
- First extraction (migration cycle 4) of the media inspector of the monolith (baseline `1eab3b9`, v0.14.0):
  `GET /api/media/info`, `/api/media/index`, `/api/media/frame`, `/api/media/metrics`, `POST /api/media/proxy`,
  `GET /api/media/proxy/{key}`, `GET /media/proxy/{key}.mp4` (Range); same JSON shapes, status codes and error texts.
- Runs the **unmodified** `streamscope` code: the handler subclasses `streamscope.app.ApiHandler` and reuses `_frame`,
  `_metrics`, `_index`, `_media`, `_serve_file`, `IndexCache`, `media.probe`, `ProxyManager.status/path_for/_build`.
  Only the key derivation and validation of `ProxyManager.request` is copied (it starts a thread); `tests/test_identity.py`
  pins it to the original, and pins the reused functions by sha256 of their source.
- Proxy key unchanged from the monolith (no version bump): keys and MP4s are interchangeable with legacy-core.
- Proxies are queued: PostgreSQL table `proxy_jobs` (database `mediainspector`) + KEDA ScaledJob (max 4), the worker runs the
  real `ProxyManager._build`. Status is identical on every replica and survives pod loss; re-queued after 90 s without
  heartbeat, at most 3 attempts, then `failed` (`the proxy worker stopped unexpectedly <n> times`).
- In-service frame affinity: `GET /api/media/frame|index` are forwarded one hop to the replica that owns
  `(resolved path, stream)` (rendezvous hashing over the headless Service), so the per-replica frame cache keeps a
  legacy-like hit rate without gateway stickiness. `MI_AFFINITY=false` disables it.
- Frame cache `cache/frames` is a per-pod emptyDir over the shared NFS cache volume.
- Additions: `X-Served-By: media-inspector`, `X-SI-Pod`, `/healthz`, `/readyz` (cache dir writable, media roots readable; not the
  DB), `/internal/status` (decoder revision, affinity counters; not routed by the gateway) and a `decoder.revision` start log.
- Deliberate differences from the monolith: a JSON body that is not an object returns 400; database outage on the two
  proxy calls returns 503 `{"error":"database unavailable"}`.
