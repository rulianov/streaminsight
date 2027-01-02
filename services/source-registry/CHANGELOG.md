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
- Channel links (backup, later measuring point) and ad marker check settings.
- Channel-profile answers warn when the receiver does not yet run the saved settings.

## 2.6.0
- Four channel profiles for alarm limits: `/api/channel-profiles`.

## 2.5.0
- No changes of its own; released with the product version.

## 2.4.0
- Saves and accepts expected content; validates the content-check settings.

## 2.3.0
- Channel settings (`GET/PUT /api/channel-settings/{id}`), stored on the LiveSource; new chart value `rbac.settings`.

## 2.2.0
- One product version. Includes the shared code of 2.2.0: per-second classification, channel status, alarm texts (draft) and the PTS_error clock fix.

## 2.1.0
- Fix: two writes at the same time in one pod could remove a source; writes to the primary store are now serialised (a waiting write gets 503 after 20 s).

## 2.0.0
- First release under the one product version. Built from the repository's current `src/` (no pinned commit).

## 1.2.0 (release 1.5)
- Cycle 16a. Primary mode sets `streaminsight.io/record=probe` on new CRs (`config.primaryRecord`, env `REG_PRIMARY_RECORD`, default `probe`, empty = none); `DELETE /api/database` with `reset_counters` now works for probe sources through the `streaminsight.io/restart-at` annotation (504 with a clear message if the controller does not answer within `config.restartTimeoutSeconds`, default 90). CRD status gains `restartHandledAt`. Mirror mode is byte-identical to 1.1.0. Rebuilt on baseline 59a07b5 (monolith 0.18.0).

## 1.1.0 (release 1.2, 2026-11-22)
- No code change. Rebuilt on baseline d8d1c6d (monolith 0.16.0, cycles 18-23: TR 101 290 correctness, live PID_error, alarm codes and active alarm state).

## 1.0.2
- Fix (cycle 11 cluster test): with `kubernetes==37.0.1` the server-side-apply CREATE of a `LiveSource` returns `None` (HTTP 201), so the follower's
  seed pass wrote every CR but then failed in `cache.upsert(None)`: `follower_writes_total` stayed 0, no `follower.synced` log, the owner uid
  of a passphrase Secret would have been missing. `KubeApi.apply_livesource` now reads the object back when apply returns no object. The
  follower also logs `follower.write_failed` (id and exception type only) for every failed write. Test: `KubeApiApplyTests`.

## 1.0.1
- History fan-out: the POST to every `REG_HISTORY_OWNERS` `/v1/admin/purge` carries `"confirmation":"DELETE"` (owners refuse it without); strict-owner unit test added.

## 1.0.0
- First extraction (migration cycle 11) of the input configuration of the monolith (baseline `1eab3b9`, v0.14.0): `POST /api/streams`,
  `POST /api/streams/{id}/enabled`, `DELETE /api/streams/{id}`, `GET /api/inputs/export`, `POST /api/inputs/import`, `POST /api/inputs/apply`.
  The handler subclasses the unmodified `ApiHandler`; the validation and import logic is the monolith's own `MonitorManager.validate_stream /
  save_stream / import_streams / set_enabled / delete_stream` running unbound on a registry-owned state (`RegistryManager`).
- `LiveSource` CRs (`streaminsight.io/v1alpha1`) in `streaminsight-ingest` hold the inputs; a passphrase lives only in a labelled Secret named like
  the CR. Name derivation `ls-<slug>-<h10>`; `spec.sourceId` holds the exact id.
- **Mirror mode** (default, this cycle): every mutation is forwarded verbatim to legacy-core, which stays authoritative; the **follower**
  (`python -m source_registry follower`, one pod, `Recreate`, mounts `legacy-core-data` read-only) mirrors legacy's `config.json` into CRs and
  Secrets (server-side apply, mass-delete guard, Lease heartbeat). A **shadow** run of the same unmodified methods is compared with legacy's
  answer (`registry_shadow_mismatch_total`).
- **Primary mode** (`REG_MODE=primary`, scratch namespaces until cycle 13): the CRs are the store; writer Lease, journal Secret for multi-object
  changes, revision from CR resourceVersions (no passphrase hash).
- Additive `/v1/sources` API (list, get, put, enabled, delete, export, import, apply, mirror state) and the history-delete fan-out
  `DELETE /v1/sources/{id}/history` (legacy-core first, then every `REG_HISTORY_OWNERS` entry).
- Documented deviations from the monolith: D1-D3b (inputs the CRD cannot hold are refused with a clear text), D5 (the placeholder of a saved
  passphrase is a per-process random token), see `archive/cycles-0-25:docs/cycle11-implementation-notes.md`.
