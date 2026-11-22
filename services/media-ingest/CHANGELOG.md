# media-ingest changelog

## 1.0.0 (cycle 20 W5/W9, not yet released)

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
