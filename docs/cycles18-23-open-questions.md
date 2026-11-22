# Cycles 18-23: open questions and defaults (2026-11-21)

Designs: cycle18-admin-page.md, cycle19-health-telemetry-and-disk.md, cycle20-pq-library-ingest-reports.md,
cycle21-alignment-viewer-inspector.md, cycle22-live-stream-reports.md, cycle23-e2e-audit.md.
Each question shows the architect's recommended default. "User:" lines record the answers.

## Cycle 18 Admin page
- 18.1 Admin unprotected now, real login as its own cycle? Default: yes.
- 18.2 Move the whole Notifications page under Admin? Default: yes.
- 18.3 Move Import/Export inputs and Clean database into Admin (no duplicates)? Default: yes.
- 18.4 Per-browser time zone now, server-wide zone later? Default: yes.
- 18.5 Server settings shown read-only? Default: yes.
- 18.6 Admin opens on "This browser", then the last section used. Default: yes.

## Cycle 19 Health
- 19.1 Telemetry-loss alert window: 10 min.
- 19.2 Separate SQLite read connection for long reads (store.py hardening) in 0.16.0: yes.
- 19.3 /tsanalyser/backups (33 GB, unreadable by the service user): show as "not attributed"; pruning is the user's decision.
- 19.4 Disk scan interval: 5 min monolith, 15 min cluster.
- 19.5 Log TELEMETRY_LOSS events (usable by notification rules): yes.
- 19.6 PostgreSQL and JetStream sizes in the cluster this cycle: yes.

## Cycle 20 PQ library, ingest, reports
- 20.1 Install paramiko, smbprotocol, WeasyPrint and pango on the lab host: yes.
- 20.2 Where do raw masters live; can lab host and k3s node mount it read-only? Default: lab NAS over NFS.
- 20.3 Who may manage remote sources (no login): anyone, private networks only.
- 20.4 Header-less .yuv support: yes, optional, after cycle 21.
- 20.5 Name clash in a PQ folder: refuse, never overwrite.
- 20.6 Report paper size: US Letter.

## Cycle 21 Alignment, viewer, Inspector
- 21.1 Playback default: Original resolution, suggest a smaller size after stalls.
- 21.2 Auto-upgrade to lossless PNG when paused: yes.
- 21.3 Non-integer frame-rate PQ: opt-in.
- 21.4 "As scored" view in the PQ viewer: later.
- 21.5 Manual alignment fix in PQ: re-score as a new job.
- 21.6 Inspector alignment: constant offset by default.

## Cycle 22 Live-stream reports
- 22.1 Down = at least 10 s without TS packets; monitor downtime excluded (shown as unknown): yes.
- 22.2 Groups = report-owned named input sets for now: yes.
- 22.3 Maintenance windows (one-off and weekly) excluded from availability: yes.
- 22.4 Install pango and fonts on the lab for PDF: yes (same as 20.1).
- 22.5 New report-service in the cluster; exact TR 101 290 counts in the cluster as phase 2: yes.
- 22.6 Hourly prune of old data (DB grew 2.6 -> 6.25 GB since 2026-11-01): yes.

## Cycle 23 E2E audit
- 23.1 PCR repetition limit: 40 ms (strict DVB), per-input override and an ATSC profile.
- 23.2 Active alarm raise/clear state: yes, raise after 2 s, clear after 10 s clean.
- 23.3 Capture file names include the UTC offset: yes.
- 23.4 Cards show "CC errors, last 15 min" instead of since start: yes.
- 23.5 Live PID_error timeout: 1 s, video and audio only.
- 23.6 Purge the old false alarms after the fix: no.

## User answers (2026-11-21)
- 18.1: Admin stays open this release; login is designed as a separate cycle.
- 20.1 / 22.4: install paramiko, smbprotocol, WeasyPrint, pango and fonts on the lab: approved.
- 20.2: raw masters will be "on the same disk or remote location which can be connected over nfs/smb/ftp. If it is on the same disk then
  app should have ftp/nfs/smb server to allow to upload files to the disk." -> cycle 20 must ADD enable/disable FTP, NFS and SMB
  SERVER endpoints for uploading to the local disk, in addition to the remote-source clients (design revision requested).
- All other defaults: accepted.
- Version numbers are assigned by the main session at merge time (coders do not bump versions).
- 20.Q7 (upload servers): approved: RPMs samba, samba-common-tools, nfs-utils, policycoreutils-python-utils; pip pyftpdlib, pyOpenSSL;
  the root-owned helper run by a systemd path unit. All protocols off until enabled in Admin.
- 20.Q8: allowed networks 192.0.2.0/24 and 203.0.113.0/24 for SFTP/FTP/SMB; NFS only 192.0.2.0/24 (editable in Admin).
