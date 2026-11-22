# report-service changelog

## 1.0.0 (cycle 22, unreleased: version assigned by the main session)

- New service: the monolith's live-stream reports (`streamscope.reporting`, installed unmodified from the baseline commit) on cluster data.
  `/api/reports/*` (same answers as the monolith) and `/v1/reports/*`; PostgreSQL database `report` (definitions, input sets, maintenance
  windows, runs with the schedule claim, source history, lease); report files on an NFS ReadWriteMany PVC.
- Data from metrics-service (report intervals and 15-minute rows), alarm-service and scte35-service (15-minute counts, outage reasons),
  health-service (events, host CPU/memory) and source-registry (names, enabled); report mails through notification-service
  `POST /v1/notifications/deliver`.
- Scheduler in the holder of a PostgreSQL lease; a run is claimed (unique index) before any work, so a period is never sent twice.
- Golden parity with the monolith on a shared synthetic history (tests/test_parity_monolith.py). Design: docs/cycle22-services.md.
