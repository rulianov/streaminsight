# Cycle 31 W1: monolith changes for the Docker form (0.21.1)

Additive changes C1-C5 from `docs/cycle31-monolith-docker.md` 6.2. Native behaviour is unchanged (tests cover both cases).

| Id | Where | Change |
|---|---|---|
| C1 | `app.py` `GroupApiHandler._healthz` / `do_GET` | `GET /api/healthz` (and HEAD): `200 {"status":"ok","version","deployment"}` after `SELECT 1` on `manager.store.db` under `store.lock` (2 s acquire timeout, below the healthcheck's 3 s); `503 {"status":"unavailable","error"}` on any failure; `Cache-Control: no-store`; no psutil, no disk scan. |
| C2 | `health.py` snapshot | `deployment` (`STREAMSCOPE_DEPLOYMENT`, default `native`) and `image` (`STREAMSCOPE_IMAGE`, default `""`). |
| C3 | `health.py` `partitions()`, `diskusage.py` `_fs_info` | Mountpoints that are regular files are skipped; overlay `/` gets `label: "container root"`, which `_fs_info` now carries into the filesystem row (a config `fs_label` still wins). Nothing changes natively. |
| C4 | `upload_servers.py` `helper_info()` | `install_command` is `STREAMSCOPE_UPLOAD_HELPER_INSTALL` when set and non-empty, else the old text. |
| C5 | `static/app.js` health host line | appends ` · Docker image <image>` when `deployment === 'docker'`. |

Version: `pyproject.toml` 0.21.1.

## Deviations and notes

- C1 is in `GroupApiHandler.do_GET`, not `ApiHandler.do_GET` (identity-pinned). It is the class the server uses, so the route is live; `/api/healthz` is checked before the cycle 30 capabilities route. If a deployment ever serves bare `ApiHandler`, healthz would 404.
- C3 needed a 2-line addition in `diskusage.py` (not named in the plan) so the label reaches the UI; without it the label would be dropped.
- `tests/cycle31/__init__.py` added so `unittest discover -t .` can import the directory.
- Contract with `packaging/docker/si-healthcheck`: it only checks for HTTP 200 on `/api/healthz`; matches.

Tests: `tests/cycle31/test_w1_docker_hooks.py` (healthz over a real socket incl. 503 for closed DB and stuck lock, partitions, `_fs_info` label, snapshot fields, helper hint override, app.js string, version).
