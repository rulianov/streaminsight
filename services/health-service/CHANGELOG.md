# Changelog

## 1.0.0
- Cycle 15: first release. Rule engine of the monolith's `HealthSampler` (vendored, ported over a persisted per-node `State`), host history,
  events with a transactional outbox to `si.v1.health.shadow.event` (shadow) or `si.v1.health.event` (live, runtime setting), `/api/health`,
  `/api/interfaces`, `/api/status`, `DELETE /api/database` fan-out and `/v1/*`. Lease `health-service` + PostgreSQL epoch, bounded pools (5 per pod).
  See docs/cycle15-implementation.md.
