# Cycle 16a, workstream registry: implementation notes

Design: `docs/design/cycle16-legacy-retirement.md` 1.1 D3/D6, 1.2 G-a/G-d, 3.3.

## G-d: primary mode sets record=probe
- `crmap.cr_body(..., record=None)` adds `streaminsight.io/record` only when given; mirror mode and the follower never pass it (body byte-identical, tested).
- `CrWriter(record=...)`: a NEW CR gets `engine=<REG_PRIMARY_ENGINE>` and `record=<REG_PRIMARY_RECORD>` (default `probe`, empty = none; chart `config.primaryRecord`). An existing CR keeps whatever record annotation it has (carry-over, like engine), so a kubectl flip is never reverted and CRs created before are not retrofitted (3.3 flips them).

## G-a: reset_counters for probe sources
1. Registry (`fanout.restart_probe`): server-side apply of `streaminsight.io/restart-at=<unix>-<random>` with its own field manager `source-registry-restart` (needs `rbac.write`; 403 -> clear error), then waits on the informer cache (`REG_RESTART_TIMEOUT_S`, default 90) for `status.phase=Running` and `status.restartHandledAt == token`.
2. source-controller: a CR whose `restart-at` differs from the pod annotation `streaminsight.io/restart-handled-at` is replaced like a spec change (make-before-break; listener class: break-before-make). The replacement carries the token, is promoted only after its KV `SOURCE_STATE` entry is fresh, and `status.restartHandledAt` echoes the active pod's token. Pods created while the annotation is present are stamped with it (no replacement loop). Removing the annotation does nothing.
3. Only after the confirmed restart does the registry clear the history (probe-gateway `clear_history` + owners) and answer `counters_reset: true`. Timeout -> `504 {"error": "... older controller ignores ..."}` and nothing is deleted.
- N-1: an old controller ignores the annotation, so the wait times out with the message above. An old CRD prunes `status.restartHandledAt`: the same timeout (the CRD in `deploy/source-registry/platform/livesources-crd.yaml` gains the field; apply it with the platform step before relying on reset).
- The registry has no NATS client; the "new pod's KV entry" is proven through the controller's own promotion gate.
- Known limit: if the replacement never reports running, the controller backs off and retries on later reconciles while the registry has already answered 504.

## Tests
`services/source-registry/tests/test_cycle16_registry.py` (12), `services/source-controller/tests/test_cycle16_restart.py` (4). `tests/fake_kube.py`: a partial server-side apply keeps spec/status.
