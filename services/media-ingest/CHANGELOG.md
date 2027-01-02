# media-ingest changelog

## 2.10.0

- Release 2.10.0: P1/P2/P3 now mean only TR 101 290 indicators and everything else is "Other"; missing indicators are monitored; the alarm list, records, CSV and search cover every stored record in the range.

## 2.9.0

- No change in this service; released together with web-ui 2.9.0.

## 2.8.2

- Product release 2.8.2; no change in this service.

## 2.8.1

- FTP no longer restarts when an account changes; FTP active mode works; SFTP accounts with only a key can sign in; Admin shows the real FTP ports.

## 2.8.0

- The FTP server can read the upload accounts (it crashed as soon as one account existed).

## 2.7.1

- Incident messages: a channel reported late as down now waits for its incident instead of being reported on its own, and a "down" that was sent is always followed by its "restored".
- A channel cannot be linked to itself; releasing an incident is said in the update; the webhook refusal names the mail ports.

## 2.7.0
- No changes of its own; released with the product version.

## 2.6.0
- No changes of its own; released with the product version.

## 2.5.0
- No changes of its own; released with the product version.

## 2.2.0
- One product version. Includes the shared code of 2.2.0: per-second classification, channel status, alarm texts (draft) and the PTS_error clock fix.

## 2.0.0
- First release under the one product version. Built from the repository's current `src/` (no pinned commit). The shared code moves from 0.16.0.

## 1.0.0 (release 1.2, 2026-11-22), cycle 21 inbox fix

- Inbox moves (auto pick-up and manual) go through `relocate.PqRelocator`, the cluster form of the monolith's
  `PqJobs.relocate`: `POST <MI_PQ_URL>/v1/relocate/check` first (a running comparison, or pq-service unreachable, keeps
  the file in state `in-use`; a manual move answers 400), then the move, then `POST /v1/relocate {old, new}` so pq-service
  rewrites its jobs and result files and records the old -> new map. A failed rewrite is retried every 30 s (in memory).
  The watcher's own map is `MI_MOVED_FILE` (default `<staging>/inbox-moved.json`). Needs pq-service with `/v1/relocate`.
- Chart: `config.pqUrl` (`MI_PQ_URL`, default `http://pq-api.streaminsight-ingest.svc.cluster.local`), NetworkPolicy
  egress to pq-service:8080; `config.catalogUrl` default fixed to the real Service name `media-catalog-api`.

### 1.0.0 base: cycle 20 W5/W9

- New service. Remote file sources (SFTP, FTP/FTPS, SMB, mounted folders) with browse, resumable imports, SHA-256 and
  sidecar checksums, reference in place; the monolith's `streamscope.ingest` logic on PostgreSQL (`ingest` database) and
  the Secret `si-ingest-sources` (write-only secrets, CAS on resourceVersion).
- Transfers claimed with `FOR UPDATE SKIP LOCKED` and a 90 s lease; a rolling update resumes from the part file.
- PQ inbox watcher (leader by PostgreSQL advisory lock) with sidecar metadata, pick-up into `pq/references` and
  `pq/outputs`, quota close.
- Optional upload servers: `media-ingest-ftp` (this image, `python -m media_ingest ftp`, non-root),
  `media-ingest-sftp` and `media-ingest-smb` (images/), enabled by scaling 0 <-> 1 from Admin > Upload servers;
  account hashes (SHA-512 crypt, NT hash, scrypt) in the Secret `si-upload-accounts`, never plaintext.
- API (same paths and texts as the monolith): `/api/ingest/*`, `/api/upload-servers*`, `/api/inbox*`; HTTPRoute off by default.
