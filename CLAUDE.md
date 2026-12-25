# Environment

## Source monolith (READ-ONLY)
- App: http://192.0.2.159/
- Server: `ssh root@192.0.2.159`
- You may inspect how it is deployed and how features work (read files,
  `ps`, `systemctl status`, `docker ps`, `cat` configs, logs, curl the app).
- NEVER make changes on this server: no writes, edits, restarts, installs,
  deletes, or config changes. If a change seems needed, stop and ask.

## Source code
- Monolith source: `./src` (treat as read-only reference; don't refactor in place).
- New microservices go in `./services/<name>/`, not in `./src`.
- Built with GitHub Copilot (ChatGPT models). Chat history is in `chat.json`
  (large: never read it whole, use grep/jq to search for specific features
  or design decisions). It shows intent; the code and the running app are
  the source of truth.
- If `./src` and the deployed server at 192.0.2.159 differ, report it, don't guess.
- Stack: <language/framework>. Run locally: `<command>`. Tests: `<command>`.

## Kubernetes (k3s, single node)
- Always use the kubeconfig:
  `kubectl get pods -A --kubeconfig=$HOME/.kube/k3s.yaml`
- Node SSH: `ssh rulianov@192.0.2.105`
- Deploy with kubectl (Helm or Kustomize manifests in `deploy/`).
- Never read or print the kubeconfig contents.

## Image build
- Build containers with Kaniko on 192.0.2.105 (as a Kubernetes job/pod in
  the k3s cluster, not local docker build).

## Image registry
- AWS ECR private registry, region us-east-1.
- Tag as `<account-id>.dkr.ecr.us-east-1.amazonaws.com/<service>:<tag>`.
- Use the existing aws CLI profile. Don't ask for or write credentials.

## Workflow
- Architecture plan lives in docs/migration-plan.md.
- Use the architect agent for design, coder agent for implementation.
- architect -> coder -> tester (code) -> deployer -> tester (cluster).
- Cycles may overlap, with these limits:
  - Design and coding (architect, coder, local unit tests) may run in parallel for
    independent cycles. No fixed count: keep coding ahead of the cluster queue by at
    most 2 finished cycles waiting for deploy/cluster test; start another cycle only
    while fewer than 2 are waiting. A third cycle may start while 2 are waiting only
    if it has no dependency (code, contract, shared service or schema) on any waiting
    or untested cycle. Check the dependencies in docs/migration-plan.md
    first; never start a cycle before the cycles it depends on are done.
  - Each parallel cycle works in its own git worktree and branch, touching only its own
    `services/<name>/`, `deploy/<name>/`, `tests/cycleN/` and `docs/design/cycleN-*.md`.
    Shared files (deploy/README.md, deploy/platform/*, docs/migration-plan.md, this file)
    are edited only by the main session when merging, never by parallel agents.
  - Deploy and cluster tests run one cycle at a time (single node: shared PostgreSQL,
    KEDA, Gateway, NFS; latency and CPU gates need a quiet node). Queue finished cycles
    and run them in order. A cycle is done only when its cluster tester reports pass.
  - Platform changes (namespaces, CNPG roles, storage, node settings) are made serially
    in the main session; if one changes a convention, re-check cycles already in flight.

## Asking the user
- Every question must be clear on its own, without reading earlier messages or tool output. Say in plain words
  (1) what you found or what led to the question, (2) what each option does, naming the files, services or
  environments it touches, (3) what you recommend and why, and (4) what happens if nothing is decided.
  Explain or avoid project shorthand (cycle numbers, internal service names, abbreviations).
