# Cycle 8: snippets for the shared files (applied by the main session, not by the coder)

The design's snippets 14.1 (CNPG role `scte35`), 14.2 (no NATS change) and 14.3 (README 5.9) are already merged on main. The code adds the following.

## deploy/README.md

### Section 5.9: replace the command block and add bullets

The `helm upgrade --install legacy-bridge-scte35` command is unchanged. Image tags: `scte35-service` `1.0.0-<sha7>`, `legacy-bridge` `1.1.0-<sha7>`.
Add after the route bullet:

```markdown
- Values: `config.ingestStart` (`first` replays the retained `EVENTS` stream on the first start, which closes the cycle 6 gap for file analyses; `new` skips it; ignored once the
  ingest has a cursor), `config.legacyFallback`, `config.legacyUrl`, `config.antiEntropySeconds`. Chart `deploy/legacy-bridge` 0.2.0 (app 1.1.0) adds `nameOverride`: the alarm release
  renders the same objects as 0.1.0 (only `app.kubernetes.io/version` and `BRIDGE_VERSION` change); do not `helm upgrade` the alarm release until its soak result is in.
- **ts-analysis 1.1.0** (chart 0.2.0) adds `config.dbOwners` (`TA_DB_OWNERS`, default `[]`): after legacy answers 200 for `DELETE /api/database` `scope=all` the facade calls
  `POST <url>/v1/admin/purge` on each owner and adds the count to `deleted.<table>` (502 `<name> is unavailable; records were partly deleted, retry` when an owner fails). Staging, once
  scte35-service is deployed and before `route.enabled=true`:
  `helm upgrade ts-analysis deploy/ts-analysis -n streaminsight-ingest --reset-then-reuse-values --set image.tag=1.1.0-<sha7> --set-json 'config.dbOwners=[{"name":"scte35-service","url":"http://scte35-service-api.streaminsight-staging.svc","table":"scte35"}]'`
  (build: `services/ts-analysis/prepare-context.sh && deploy/kaniko/build.sh ts-analysis ... 1.1.0-<sha7>`). Without it "clean all" leaves native SCTE-35 rows (accepted gap until cycle 15).
- Local checks (no cluster): `tests/cycle8/run-local.sh`.
```

### Section 5 deployment order

Item 8: "scte35-service (with the `legacy-bridge-scte35` release; ts-analysis 1.1.0 `dbOwners` before the route is enabled)".

## docs/migration-plan.md

- Cycle 8 block status: `**Status: CODED (2026-11-04), local tests pass; deploy/cluster test pending (queued behind the cycle 7 soak).**` plus: "ts-analysis 1.1.0 purge fan-out
  (`TA_DB_OWNERS`) implemented in this cycle (user-accepted way to close the 'clean all' gap)"; "legacy-bridge 1.1.0 (scte35 spec, `nameOverride` chart 0.2.0)"; "scte35-service 1.0.0".
- Cycle 6 block: the accepted gap (file SCTE-35 events not in the monolith's `scte35` table) is closed by cycle 8 once the route is enabled; the "clean all" side effect is closed by ts-analysis 1.1.0 `dbOwners`.
- Section 2 / services table: ts-analysis row version 1.1.0.
- Findings (append to the design's F1-F4):
  - **F5**: SQLite's LIKE reads the pattern as a C string: a NUL in `q` ends the pattern (`q=%00` matches every row). Measured against the baseline; replicated in scte35-service (design 1.2 had guessed "matches nothing").
  - **F6**: LIKE patterns above 50,000 bytes raise `sqlite3.OperationalError` in the monolith (connection dropped); replicated.
  - **F7**: the facet and list tie orders measured on SQLite 3.40.1/3.43.2 also hold on 3.54.1.

## docs/cycle7-bridge-alarms.md (optional note)

The bridge's `Config.kv_key` and default resync subject now derive from `BRIDGE_TABLES`; for `alarms` the values are unchanged.

## CLAUDE.md

No change.
