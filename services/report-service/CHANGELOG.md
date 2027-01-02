# report-service changelog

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
- New "One-page summary" report section with the same figures as the technical report.

## 2.2.0
- Availability method 2 (default): Down means 10 s without signal, with heavy loss, without tables, picture or sound. Method 1 (as 2.1.0) is selectable per report.
- One product version. Includes the shared code of 2.2.0: per-second classification, channel status, alarm texts (draft) and the PTS_error clock fix.

## 2.0.0
- First release under the one product version. Built from the repository's current `src/` (no pinned commit). The shared code moves from 0.16.0.

## 1.0.0 (release 1.2, 2026-11-22; cycle 22)

- New service: the monolith's live-stream reports (`streamscope.reporting`, installed unmodified from the baseline commit) on cluster data.
  `/api/reports/*` (same answers as the monolith) and `/v1/reports/*`; PostgreSQL database `report` (definitions, input sets, maintenance
  windows, runs with the schedule claim, source history, lease); report files on an NFS ReadWriteMany PVC.
- Data from metrics-service (report intervals and 15-minute rows), alarm-service and scte35-service (15-minute counts, outage reasons),
  health-service (events, host CPU/memory) and source-registry (names, enabled); report mails through notification-service
  `POST /v1/notifications/deliver`.
- Scheduler in the holder of a PostgreSQL lease; a run is claimed (unique index) before any work, so a period is never sent twice.
- Golden parity with the monolith on a shared synthetic history (tests/test_parity_monolith.py). Design: docs/design/cycle22-services.md.
