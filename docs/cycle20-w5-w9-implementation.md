# Cycle 20 W5 + W9: file sources, upload servers, inbox (implementation notes)

Design: `docs/cycle20-pq-library-ingest-reports.md` sections 6 (remote sources, 6.8 monolith) and 6A (upload servers),
work streams W5 and W9. Answers: `docs/cycles18-23-open-questions.md` (20.Q7 packages + root helper approved, 20.Q8
networks `192.0.2.0/24` and `203.0.113.0/24`, NFS only `192.0.2.0/24`). No version was bumped (main session at merge).
Nothing was run against the lab host, the cluster or ECR.

## What changed

| Area | Files |
|---|---|
| Remote sources (client) | `src/streamscope/ingest.py`: `IngestManager` (sources, `ingest.json` 0600, transfers in `cache/ingest/<id>.json`, worker threads, watch folders, in-place roots), `NetGuard` (SSRF), `remote_join`/`clean_relative` (path confinement), clients `SftpClient` (paramiko, pinned `SHA256:` host key), `FtpClient` (ftplib, FTPS explicit TLS, `REST` resume), `SmbClient` (smbprotocol), `FolderClient` (local read-only), `apply_inplace_roots` |
| Upload servers (app side) | `src/streamscope/upload_servers.py` (desired state, write-only secrets, helper status/policy, FTP child), `src/streamscope/ftpserver.py` (`python -m streamscope.ftpserver`, pyftpdlib), `src/streamscope/inbox.py` (`InboxWatcher`) |
| Root side | `packaging/upload-servers/`: `install.sh`, `streamscope-upload-servers` (helper, stdlib only, Python 3.9+), `streamscope-upload-servers.path`, `.service`, `policy.example.json` |
| Routes | `src/streamscope/app.py`: one contiguous block per method dispatching `/api/ingest/*`, `/api/upload-servers*`, `/api/inbox*` to `_ingest_api` (+ `_ingest_route`, `_servers_route`), constructor lines in `main()` and stop calls |
| UI | Admin sub-sections **Upload servers** (`#admin/uploads`) and **File sources** (`#admin/sources`) appended to `#admin-nav` and after `#admin-server`; dialogs `#upload-account-dialog`, `#ingest-source-dialog`, `#ingest-browse-dialog`; `app.js` block "Admin: upload servers and file sources" (`loadAdminUploads`, `renderUploadServers`, `saveUploadServer`, `openUploadAccount`, `loadAdminSources`, `openIngestSource`, `openIngestBrowse`, `loadIngestTransfers`); `styles.css` block `.us-*` (variables only) |
| Extras | `pyproject.toml` `[project.optional-dependencies]` `ingest` (paramiko, smbprotocol) and `upload-servers` (pyftpdlib, pyOpenSSL) |
| Containers | `services/media-ingest/` (1.0.0, `python -m media_ingest api|migrate|ftp`, `images/sftp`, `images/smb`), `deploy/media-ingest/` (chart 0.1.0, examples) |
| Tests | `tests/test_ingest.py`, `tests/test_upload_servers.py`, `tests/cycle20/ingest-upload-golden/` (rendered configs), `tests/cycle20/ingest-chart/`, `tests/cycle20/ingest-ui/run_local.py`, `tests/cycle20/ingest-cluster-check.sh`, `services/media-ingest/tests/`; `tests/cycle18/test_admin_page.py` `SECTIONS` += uploads, sources (the guide's step 4) |

## Behaviour notes

* **API** exactly as design 6.6 and 6A.6. 404 for unknown ids, 409 for name clashes and state conflicts, 400 with the
  verbatim texts (`NFS needs at least one allowed network`, `the system helper is not installed; see the install steps`,
  `<cidr> is outside the networks the administrator allows`, `at most 8 upload accounts`, `source <name> is disabled`).
* **Secrets**: source `password`/`private_key` only in `ingest.json` (0600) / the Secret; API returns `password_set`,
  `private_key_set`. Blank keeps; `clear_secrets: [...]` removes; a change of type/host/port/share drops stored secrets and
  the pinned host key (an edited destination never receives the old password). Errors are scrubbed (`<secret>`).
  Upload-account FTP passwords are kept only as scrypt hashes; SFTP/SMB passwords go to `upload-servers.secrets.json`
  (0600) and the helper deletes the file after every run (also after a refused run).
* **SSRF**: resolve once, every answer must pass, connect to the checked IP (FTP keeps the host name for TLS); loopback,
  link-local, unspecified, multicast, broadcast always refused; IPv4-mapped IPv6 unwrapped; 6to4/Teredo refused;
  `ingest_allowed_networks` (config only) default RFC 1918 + ULA, `ingest_deny_networks` extra. FTP data connections go to
  the control peer only (`trust_server_pasv_ipv4_address = False`).
* **Transfers**: `.staging/ingest-<id>.part`, resume from the part size (re-hashed first), restart from 0 if the remote
  size/mtime changed, verify size + remote stat after the copy, sidecar `<name>.sha256`/`.md5`, finalize with
  `uploads.finalize_file` (never overwrites: `conflict`, then `rename`/`retry`), metadata with `origin.kind = ingest`.
  Retries 10, 20, 40, 80 s then `failed`; `waiting` (no space) retried every 60 s. `verify: size` skips hashing.
* **In-place folder sources** become library roots (`kind: inplace`, never deletable), PQ roots (`Source: <name>`) and TS
  media roots at runtime; disabling removes them.
* **Inbox watcher**: polling every 5 s; signature = size, mtime and **ctime** (catches writes behind a sticky SMB mtime);
  FTP completions immediate; rename fast path (a temp name of the same size vanished, or the file was already older than
  the quiet period) after 10 s; else `quiet_s`. Sidecar `<file>.si.json` <= 64 KiB, validated by `clean_media_meta`,
  consumed; hostile sidecars are ignored with a warning. `references/` -> PQ references, `encodes/` -> PQ outputs (clash ->
  `conflict`, manual move with a new name). Quota: closes (folders the app owns -> 0555, flag for FTP 552) at the quota or
  when free < 2 GiB + 10 GiB; reopens below 90 %. Moves out of a closed inbox open the folder for that move only.
* **Inbox files used by comparisons (cycle 21 fix)**: users start PQ comparisons on inbox files before the pick-up, and
  the move used to leave those jobs, their results, reports, the frame viewer and Inspector links on a path that no
  longer existed. Every move out of the inbox (auto and manual) now goes through `PqJobs.relocate(old, move)`, under the
  queue lock: while a **running** comparison decodes the file the move waits (state `in-use`, error names the job,
  retried every scan once the file has been unchanged 10 s; a manual move answers 400); otherwise the file is moved and
  every queued, finished and failed job (`reference/output.path`, `name`) and its `<id>.result.json` side paths are
  rewritten, so reports and the viewer keep working. The old -> new map is kept in `<data>/inbox-moved.json` (last
  5000 moves): `PqJobs.resolve` (submit with a stale selection) and the media/frame API (`ApiHandler._media`, open pages
  and old Inspector links) fall back to it. Metadata written while the file waited is carried to the new path; the
  checksum runs once, on the final path. Chosen over "never move a referenced file" because a referenced multi-GB master
  would then stay in the inbox for good and count against the inbox quota.
* **FTP child**: restarted on every account/option change; clients outside the allowed networks are dropped before the
  banner; TLS required unless "plain allowed"; permissions `elawdfm` (no download); `552 Upload quota exceeded` while closed.
  Self-signed ECDSA certificate in `<data>/upload-servers/` (fingerprint shown in Admin).

## Deviations from the design (and why)

1. **Route names**: the brief said `/api/servers/*`; the design's binding API is `/api/upload-servers*` and `/api/inbox*`
   (also the HTTPRoute prefixes), so those are used.
2. **Admin placement**: section 8 says *append* the two buttons and insert the sections after `#admin-server` (6A.9 says
   "after Inputs"). Appended, which matches the cycle 18 guide and keeps the diff away from other cycles' edits.
3. **Templates**: the helper renders its configs from code (stdlib, one root-owned file) instead of a `templates/`
   folder; the rendered goldens live in `tests/cycle20/ingest-upload-golden/`.
4. **Samba globals**: `server min protocol = SMB3` cannot live in a share include, so the helper writes
   `/etc/samba/streamscope-global.conf` included inside `[global]` **only when it owns smbd** (`manage_units.smb`); the
   share include goes at the end of `smb.conf`.
5. **Account locking**: locking uses `usermod -L --expiredate 1` (an expired account is refused for keys too; `-L` alone
   does not stop key logins with `UsePAM yes`). SMB-only accounts never get a usable system password (Samba keeps its
   own NT hash), so they cannot open an SSH session or a port forward.
6. **Upload-server pods** (SFTP/SMB) keep a writable root filesystem: the entrypoints add users to `/etc/passwd`. They run
   as root with `drop: ALL` and only `SYS_CHROOT, SETUID, SETGID, CHOWN, DAC_OVERRIDE, FOWNER, NET_BIND_SERVICE`.
7. **Kubernetes allowed networks**: per-protocol networks chosen in Admin are enforced inside the FTP pod; SFTP and SMB
   pods are limited by the chart's `uploadServers.allowedNetworksMax` (LoadBalancer source ranges + NetworkPolicy + Samba
   `hosts allow`). 
8. **PQ page** browse/import hooks were not added (the PQ page rewrite W2 owns those files); import is reachable from
   Admin > File sources > Browse. The library "new" badge for inbox files is W2's.
9. `ionice` for checksum jobs is not applied (a thread cannot be re-prioritised from Python without a syscall wrapper).
10. The container needs **media-catalog >= 1.2.0** (W1c) for `PUT /v1/files/meta` with the cycle 20 fields.

## Tests (all offline)

```
PYTHONPATH=src python -m unittest tests.test_ingest tests.test_upload_servers -v           # 62 tests (paramiko, pyftpdlib, pyOpenSSL used when installed)
python3 -m unittest discover -s tests/cycle18 -t tests                                      # Admin page (SECTIONS extended)
python -m unittest discover -s tests/cycle20/ingest-chart                                   # helm template checks (needs helm + PyYAML)
cd services/media-ingest && PYTHONPATH=../../src:src python -m unittest discover -s tests  # media-ingest (MemoryStore, fake Kube)
```

* `test_ingest.py`: SSRF (always-denied ranges, mapped IPv6, 6to4, mixed answers, DNS answer changing between calls: the
  connection goes to the first checked IP and the resolver runs once), traversal (`..`, `..\\`, NUL, `%2e%2e` literal),
  folder symlinks never followed out, secrets never in API output, files or logs (scrubbed errors), destination change
  drops secrets, disable pauses / enable resumes, browse paging, in-place roots, feature switch, import with SHA-256 and
  metadata, resume with re-hash, changed remote restarts, conflict + rename, sidecar match/mismatch, backoff sequence,
  waiting for space, persistence across restart, watch stability rule. **Real protocols**: an in-process paramiko SFTP
  server (host-key pinning, wrong key refused, resume from an odd offset, scrubbed wrong password) and a pyftpdlib FTP
  server (browse, resumed import with `REST`).
* `test_upload_servers.py`: desired-state validation (CIDRs outside the policy, NFS without networks, helper missing,
  policy-limited protocols, account names, key formats incl. type/blob mismatch, 9th account, options), FTP passwords
  only as scrypt, secrets file 0600 with SFTP/SMB passwords only, nothing in API output or logs; **helper** against a temp
  root with stubbed commands: golden renders, writes only `WRITABLE_FILES` (+ key files) and nothing outside the root,
  symlink escape refused, account commands, secrets consumed, only `siup-` users removed, refusals (inbox, networks,
  names, keys, count, protocol not permitted), newline-injection in passwords refused, `sshd -t` failure restores the
  previous drop-in, disable and `--disable-all`, not-owned daemons only reloaded, status, CLI `--dry-run`; **inbox**
  states with a fake clock, rename fast path, temp names, FTP completion with account defaults, sidecar and hostile
  sidecars, clash/manual move, quota close/reopen with mode checks and hysteresis, auto-move while closed; **FTP child
  for real** on 127.0.0.1: FTPS required, upload + `on_file_received` event, passive range, no download, wrong
  password, 552 when closed, client outside the networks dropped before the banner, plain FTP when allowed, disable stops
  the child.
* Also green: `tests/test_library.py`, `tests/test_uploads.py`, `tests/test_accessibility.py`, `tests/test_links.py`,
  `tests/ui-theme/test_ui_theme.py`, the helper with the lab's Python version (`/usr/bin/python3` 3.9, `--dry-run`).
* Browser (local monolith, `tests/cycle20/ingest-ui/run_local.py`, 1440 px and 375 px, dark and light): Upload servers
  cards, FTPS enabled from the card (error "cannot listen on port 21" shown as a state when not permitted), FTP account
  created, a real FTPS upload into `encodes/` moved to PQ outputs at once and one in `other/` stayed `ready`; File sources:
  folder source created, browsed, two files imported with SHA-256; no horizontal scroll at 375 px; no console errors
  apart from the expected 400 of the NFS save without networks. `tests/cycle20/ingest-cluster-check.sh` passed 8/8
  against that local monolith.

## Lab install procedure (main session, after the user approves deploying 0.16.0; run as root on 192.0.2.159)

Prerequisites: the 0.16.0 code (with this change) is installed into `/opt/streamscope/venv` the usual way and
`streamscope.service` was restarted; `/etc/streamscope/config.json` has `database` under `/tsanalyser/lib/streamscope`
so the inbox is `/tsanalyser/lib/streamscope/pq/inbox` (check: `ls -d /tsanalyser/lib/streamscope/pq/inbox`; if
`pq_dir` is set, use `<pq_dir>/inbox` below). Copy the repo folder `packaging/upload-servers/` to the host (e.g.
`/root/si-packaging/upload-servers/`). Record the pre-state for rollback:

```
rpm -q samba samba-common-tools nfs-utils policycoreutils-python-utils; /opt/streamscope/venv/bin/pip list | grep -Ei 'paramiko|smbprotocol|pyftpdlib|pyopenssl'
ss -ltnp | grep -E ':(21|445|2049|111)\b'; sshd -T > /root/sshd-T.before; ls /etc/ssh/sshd_config.d/ /etc/exports.d/ 2>&1
```

1. **Client libraries for File sources** (20.1, approved), as the service user:
   `runuser -u streamscope -- /opt/streamscope/venv/bin/pip install 'paramiko>=3.4,<6' 'smbprotocol>=1.15,<2'`
   (WeasyPrint/pango are W6's step.)
2. **Upload servers** (20.Q7, approved), one command, idempotent, prints each change:
   ```
   cd /root/si-packaging/upload-servers
   ./install.sh --protocols sftp,ftp,smb,nfs --inbox /tsanalyser/lib/streamscope/pq/inbox \
                --networks 192.0.2.0/24,203.0.113.0/24 --venv /opt/streamscope/venv --user streamscope
   ```
   It installs RPMs `samba samba-common-tools policycoreutils-python-utils nfs-utils` (openssh-server is present), pip
   `pyftpdlib pyOpenSSL` into the venv as `streamscope`, the helper `/usr/local/libexec/streamscope-upload-servers`
   (root:root 0755), units `/etc/systemd/system/streamscope-upload-servers.{path,service}`, the policy
   `/etc/streamscope-helper/policy.json` (root:root 0644; uid/gid of `streamscope` = 996; `manage_units` smb/nfs true
   only if no other shares/exports exist), groups `siup-sftp` `siup-smb`, `/srv/streamscope-upload{,/inbox}` and
   `/etc/ssh/streamscope_keys` (root 0755), `<inbox>/{references,encodes,other}` (2775 streamscope), enables **only**
   `streamscope-upload-servers.path` and runs the helper once. No change to `streamscope.service` (FTP uses its
   `CAP_NET_BIND_SERVICE`).
3. **Restart the app once** so the FTP child can import pyftpdlib (`systemctl restart streamscope`).
4. **Verify nothing is exposed yet**: `ss -ltnp | grep -E ':(21|445|2049)\b'` empty; `diff <(sshd -T) /root/sshd-T.before`
   empty; `cat /run/streamscope-upload-servers/status.json` shows `"state": "ok"`, all servers `off`;
   `systemctl status streamscope-upload-servers.path` active; Admin > Upload servers shows the helper installed, all off.
5. **Per protocol** (design 9, lab step 7), in Admin > Upload servers, allowed networks `192.0.2.0/24` (+`203.0.113.0/24`
   for SFTP/FTP/SMB; NFS only `192.0.2.0/24`):
   * SFTP: create account `lab1` (key), enable; `sshd -t` passes (helper); `sftp siup-lab1@<host>` lands in `/inbox`;
     `ssh siup-lab1@<host>` gets no shell; `sshd -T -C user=siup-lab1,addr=192.0.2.1,host=x | grep -i denyusers` shows `*`.
   * FTPS: account with FTP, enable; `lftp -e 'set ftp:ssl-force true; put big.mov; bye' -u <acct> <host>`; completion at
     once; plain FTP refused until "Also allow plain FTP" is set; passive 50000-50049.
   * SMB: enable; `testparm -s` passes; copy into `\\<host>\pq-inbox\encodes`; `ausearch -m avc -ts recent` empty.
     **Risk**: smbd may need search on the parents of `/tsanalyser/lib/streamscope` (label `default_t`). If AVCs appear,
     stop and report; do not turn on `samba_export_all_rw` without the user's approval.
   * NFS: enable; `exportfs -v` lists only the inbox to `192.0.2.0/24`; from a lab client `mount -t nfs4 <host>:/tsanalyser/lib/streamscope/pq/inbox /mnt/x`.
   * Path unit trigger: after each Save, `journalctl -u streamscope-upload-servers.service -n 20` shows a run (the app
     replaces the file atomically; if a run is missing, `systemctl start streamscope-upload-servers.service` and report).
   * Quota: set 5 GiB, upload past it: every protocol refuses writes, FTP answers 552; delete below 90 %: reopens.
6. **Disable each protocol**: its port closes (`ss -ltn`), the Match block / share / export is gone, accounts locked
   (`passwd -S siup-lab1` shows `L`, `chage -l` expired).

**Rollback**: `./install.sh --remove` (helper `--disable-all`: protocols off, `siup-*` users and keys removed, its
config files and include lines removed, units disabled and deleted, SELinux rule `semanage fcontext -d`, groups removed;
RPMs, pip packages and the inbox files are left), then optionally
`runuser -u streamscope -- /opt/streamscope/venv/bin/pip uninstall -y pyftpdlib pyOpenSSL paramiko smbprotocol` and
`dnf remove samba samba-common-tools nfs-utils policycoreutils-python-utils` (only if they were absent before), and the
usual app rollback to 0.15.0. Check with the pre-state commands above.

## Kubernetes (deployer, one cycle at a time)

1. `deploy/media-ingest/db-init.sh` (database and role `ingest`, Secret `media-ingest-db`).
2. Images: `BASELINE=<cycle 20 merge sha> services/media-ingest/prepare-context.sh`, then Kaniko builds of
   `media-ingest`, `media-ingest-sftp`, `media-ingest-smb` (pin `debian:bookworm-slim` by digest with `--build-arg`).
3. `helm upgrade --install media-ingest deploy/media-ingest -n streaminsight-ingest -f deploy/media-ingest/examples/values-lab.yaml --set image...`
   (route off). Needs media-catalog 1.2.0 for metadata writes. `uploadServers.*.enabled` only creates 0-replica
   Deployments; SFTP/SMB need `allowRootPods=true` (namespace PSA privileged), FTP needs `masqueradeAddress`.
4. `BASE=http://<gateway> tests/cycle20/ingest-cluster-check.sh` after `route.enabled=true`.
5. Shared files for the main session: `docs/migration-plan.md` Appendix A rows `/api/ingest*`, `/api/upload-servers*`,
   `/api/inbox*`; `deploy/README.md`; `deploy/platform/site.env` `INSTALL_SMB_CSI=false`; `pq/inbox` in the si-media
   init Job (W1c).

## Not verified here

* Anything on the lab host (install script, helper with real `useradd`/`sshd -t`/`testparm`/`exportfs`/`semanage`,
  SELinux labels, path-unit triggering on atomic replace, port 21 with the service's ambient capability).
* Real SMB transfers (`SmbClient` is exercised only through its interface; no SMB server here) and the SFTP/SMB images
  (not built). FTPS client imports were tested with plain FTP against pyftpdlib; FTPS with certificate verification only
  through the upload server tests.
* The media-ingest PostgreSQL SQL (`PgStore`) and Kubernetes client (`KubeApi`) against real services; the chart was
  only rendered (`helm template`, `helm lint`).
* Throughput of paramiko/pyftpdlib for large files (design asks the lab test to measure it).
* Cycle 21 inbox fix: only the monolith (`inbox.py`, `pq_jobs.py`, `app.py`) was changed and tested offline; the
  media-ingest container builds `InboxWatcher` without `relocate`, so it keeps moving without the rewrite until wired.
