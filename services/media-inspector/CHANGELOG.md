# Changelog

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
