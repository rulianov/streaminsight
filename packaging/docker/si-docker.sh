#!/usr/bin/env bash
# StreamInsight monolith (streamscope) on Docker: install, migrate from the native systemd install, upgrade, rollback, backup, restore.
# Design: docs/design/cycle31-monolith-docker.md section 4; operator guide: packaging/docker/README.md.
#
#   si-docker.sh [--dry-run] [--yes] [--test] <command> [args]
#   --test  isolated test mode for a shared host: prefix si-c31- (SI_PREFIX), home /opt/si-c31, own conf/data dirs under it,
#           HTTP 18080 / FTP 12121, project and container names prefixed, no host-wide changes (see README "Test host").
#
# Commands
#   preflight                      read-only checks (Docker >= 24.0.6, compose v2, data-root space, rmem_max, config)
#   install [--tag T] [--bundle D] fresh install on a host that has /etc/streamscope/config.json and a data directory
#   migrate-from-native [..]       same as install, plus: online backup, stop + disable the native unit, start the container;
#                                  automatic revert-to-native when the container does not become healthy
#   revert-to-native               container down, native service enabled and started (same paths, same uid: no data move)
#   upgrade <tag> | --bundle <D>   backup, switch SI_TAG (old .env kept as .env.prev), health wait, automatic rollback
#   rollback                       swap .env.prev back and recreate the container
#   backup [--with-media]          online SQLite backup + /etc/streamscope + .env into SI_HOME/backups/<timestamp>/
#   restore <backup-dir>           stop, restore database and config, start
#   status | logs [args] | start | stop | reconfigure
#   upload-helper [args]           run packaging/upload-servers/install.sh (SFTP/SMB/NFS upload servers stay native on the host)
#   verify-bundle <dir>            check SHA256SUMS of an offline bundle
#   offline-bundle <tag> [outdir]  build the offline bundle (needs Docker + registry access; wraps make-bundle.sh)
#   bench-prep                     prepare the native-vs-container A/B benchmark (docs/design/cycle31-monolith-docker.md 2.4)
#   bench-switch native|docker     stop the other mode and start the named one (one mode at a time)
#   test-cleanup [--purge-data]    remove only objects carrying this prefix/label (containers, recorded images, SI_HOME files)
#   derive-binds [config.json]     print the bind-mount set derived from a config as JSON (used by tests; needs only python3)
#
# Settings (environment; defaults in brackets)
#   SI_HOME [/opt/streaminsight-docker]  SI_CONFIG [/etc/streamscope/config.json]  SI_SVC_USER [streamscope]
#   SI_NATIVE_UNIT [streamscope]  SI_IMAGE [docker.io/rulianov/streaminsight-streamscope]  SI_TAG [from .env, else 2.10.0]  SI_HEALTH_WAIT [240 s]
#   SI_DOCKER_BIN [docker]  SI_ASSUME_YES=1 (same as --yes)
# No credential is read, printed or stored here. config.json (may hold SRT passphrases) is parsed, never echoed.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DRY=0; YES="${SI_ASSUME_YES:-0}"; TEST=0
while [[ "${1:-}" == --* ]]; do
  case "$1" in --dry-run) DRY=1; shift;; --yes|-y) YES=1; shift;; --test) TEST=1; shift;;
    --help|-h) sed -n '2,40p' "${BASH_SOURCE[0]}"; exit 0;; *) break;; esac
done
CMD="${1:-}"; shift || true

# Test mode (--test): everything is prefixed and isolated so a shared host with unrelated containers is not disturbed:
# project/container names SI_PREFIX (default si-c31-), home /opt/si-c31, own conf and data dirs, ports 18080/12121,
# no sysctl, no daemon.json, no Docker restart, no native unit handling, cleanup removes only labelled objects.
if ((TEST)); then
  : "${SI_PREFIX:=si-c31-}"; : "${SI_HOME:=/opt/${SI_PREFIX%-}}"
  : "${SI_CONF_DIR:=$SI_HOME/conf}"; : "${SI_DATA:=$SI_HOME/data}"; : "${SI_HTTP_PORT:=18080}"; : "${SI_FTP_PORT:=12121}"
fi
SI_HOME="${SI_HOME:-/opt/streaminsight-docker}"
# Values written by an earlier install win over defaults (but not over variables exported by the caller).
if [[ -f "$SI_HOME/.env" ]]; then
  while IFS='=' read -r k v; do [[ "$k" =~ ^SI_[A-Z_]+$ && -z "${!k+x}" ]] && export "$k=$v" || :; done < "$SI_HOME/.env"
fi
SI_PREFIX="${SI_PREFIX:-}"
SI_PROJECT="${SI_PROJECT:-${SI_PREFIX:+${SI_PREFIX%-}}}"; SI_PROJECT="${SI_PROJECT:-streaminsight}"
CONTAINER="${SI_PREFIX}streamscope"
SI_CONF_DIR="${SI_CONF_DIR:-/etc/streamscope}"
SI_CONFIG="${SI_CONFIG:-$SI_CONF_DIR/config.json}"
LABEL_KEY="streaminsight.test-prefix"
SI_SVC_USER="${SI_SVC_USER:-streamscope}"
SI_NATIVE_UNIT="${SI_NATIVE_UNIT:-streamscope}"
SI_HEALTH_WAIT="${SI_HEALTH_WAIT:-240}"
DOCKER="${SI_DOCKER_BIN:-docker}"
DEFAULT_IMAGE="docker.io/rulianov/streaminsight-streamscope"   # public; override with SI_IMAGE
DEFAULT_TAG="2.10.0"                                  # release used by install when no --tag/--bundle/SI_TAG
MIN_DOCKER="24.0.6"

log()  { printf '[si-docker] %s\n' "$*"; }
warn() { printf '[si-docker] WARNING: %s\n' "$*" >&2; }
die()  { printf '[si-docker] ERROR: %s\n' "$*" >&2; exit 1; }
run()  { if ((DRY)); then printf '+'; printf ' %q' "$@"; echo; else "$@"; fi; }
# External read-only checks cannot run in --dry-run on a host without Docker: say what would be checked.
check() { local what="$1"; shift; if ((DRY)); then log "[dry-run] would check: $what"; else "$@" || die "preflight failed: $what"; fi; }
confirm() { ((YES || DRY)) && return 0; read -r -p "[si-docker] $1 [y/N] " a; [[ "$a" == y || "$a" == Y ]]; }

load_env() {
  if [[ -f "$SI_HOME/.env" ]]; then set -a; source "$SI_HOME/.env"; set +a; fi
  SI_IMAGE="${SI_IMAGE:-$DEFAULT_IMAGE}"
}
compose_files() {
  CF=(--project-directory "$SI_HOME" --env-file "$SI_HOME/.env" -f "$SI_HOME/compose.yaml")
  [[ -f "$SI_HOME/compose.override.yaml" ]] && CF+=(-f "$SI_HOME/compose.override.yaml")
  return 0
}
# The shell environment beats --env-file in compose interpolation, and load_env exported the values read BEFORE render_env /
# rollback changed .env (stale SI_TAG: upgrade kept the old image, rollback kept the failed one). .env is authoritative here.
compose() {
  compose_files
  if [[ -f "$SI_HOME/.env" ]]; then set -a; source "$SI_HOME/.env"; set +a; fi
  run "$DOCKER" compose "${CF[@]}" "$@"
}

# ---------- config parsing (python3 stdlib only; never prints values other than paths and ints) ----------
derive_binds() {
  local cfg="${1:-$SI_CONFIG}"
  python3 - "$cfg" <<'PY'
import json, posixpath, sys
cfg = json.load(open(sys.argv[1], encoding="utf-8"))
def norm(p):
    p = posixpath.normpath(str(p))
    if not p.startswith("/"):
        sys.exit("config path is not absolute: %s" % p)
    return p
db = norm(cfg.get("database", "/var/lib/streamscope/streamscope.db"))
data = posixpath.dirname(db)
dirs = [norm(cfg[k]) for k in ("capture_dir", "upload_dir", "cache_dir") if cfg.get(k)]
dirs += [norm(p) for p in cfg.get("media_dirs") or []]
def under(p, root):
    return p == root or p.startswith(root.rstrip("/") + "/")
extra = sorted({d for d in dirs if not under(d, data)})
roots = [d for d in extra if not any(o != d and under(d, o) for o in extra)]
print(json.dumps({"data": data, "database": db, "extra_binds": roots,
                  "http_port": int(cfg.get("http_port", 80)), "rcvbuf_bytes": int(cfg.get("rcvbuf_bytes", 0)),
                  "streams": len(cfg.get("streams") or [])}, sort_keys=True))
PY
}
json_get() { python3 -c 'import json,sys; v=json.loads(sys.argv[1])[sys.argv[2]]; print("\n".join(v) if isinstance(v,list) else v)' "$1" "$2"; }

# ---------- checks ----------
ver_ge() { [[ "$(printf '%s\n%s\n' "$2" "$1" | sort -V | head -1)" == "$2" ]]; }
cmd_preflight() {
  log "preflight"
  [[ -f "$SI_CONFIG" ]] || die "config not found: $SI_CONFIG"
  local d; d="$(derive_binds "$SI_CONFIG")"; log "config ok: data root $(json_get "$d" data), $(json_get "$d" streams) inputs, port $(json_get "$d" http_port)"
  check "root privileges" test "$(id -u)" = 0
  check "Docker Engine >= $MIN_DOCKER" bash -c "v=\$($DOCKER version --format '{{.Server.Version}}' 2>/dev/null) && [ \"\$(printf '%s\n%s\n' \"$MIN_DOCKER\" \"\${v%%[-+]*}\" | sort -V | head -1)\" = \"$MIN_DOCKER\" ]"
  check "docker compose v2" "$DOCKER" compose version
  check "Docker data-root has >= 10 GB free (root filesystem is often small: see host/daemon.json)" bash -c \
    "r=\$($DOCKER info --format '{{.DockerRootDir}}'); [ \"\$(df --output=avail -B1G \"\$r\" | tail -1 | tr -d ' ')\" -ge 10 ]"
  local want have; want="$(json_get "$d" rcvbuf_bytes)"; have="$(cat /proc/sys/net/core/rmem_max 2>/dev/null || echo 0)"
  if ((have < want)); then warn "net.core.rmem_max=$have < rcvbuf_bytes=$want: install host/90-streamscope.conf (install does it)"; fi
  local hp="${SI_HTTP_PORT:-$(json_get "$d" http_port)}"
  if ! ((DRY)) && ! [[ -f "$SI_HOME/.env" ]] && command -v ss >/dev/null && ss -ltnH "sport = :$hp" | grep -q .; then
    die "TCP port $hp is already in use on this host: set http_port in $SI_CONFIG (and SI_HTTP_PORT) to a free port"
  fi
  [[ "$(json_get "$d" http_port)" == "$hp" ]] || warn "SI_HTTP_PORT=$hp differs from http_port=$(json_get "$d" http_port) in $SI_CONFIG: the app listens on the config value; fix one of them"
  [[ -z "${SI_SHARE_PORT:-}" ]] || log "read-only page: port $SI_SHARE_PORT is opened too (firewall: allow only who should read it)"
  if command -v firewall-cmd >/dev/null && firewall-cmd --state >/dev/null 2>&1; then
    warn "firewalld is active: open TCP $hp (and the FTP ports if used), e.g. firewall-cmd --add-port=$hp/tcp (runtime only unless --permanent). Host network = host firewall rules."
  fi
  # D8: the app saves config.json atomically through config.tmp in the same directory: that directory must be writable by SI_UID.
  local cdir cuid cown cmode; cdir="$(dirname "$SI_CONFIG")"; cuid="${SI_UID:-$(id -u "$SI_SVC_USER" 2>/dev/null || echo 996)}"
  if ((DRY)); then log "[dry-run] would check: $cdir writable by uid $cuid (the app writes config.tmp there)"
  elif [[ -d "$cdir" ]]; then
    cown="$(stat -c %u "$cdir" 2>/dev/null || echo -1)"; cmode="$(stat -c %a "$cdir" 2>/dev/null || echo 000)"
    if ! { [[ "$cown" == "$cuid" && "${cmode: -3:1}" =~ [2367] ]] || [[ "${cmode: -1}" =~ [2367] ]]; }; then
      warn "config directory $cdir (owner uid $cown, mode $cmode) is not writable by uid $cuid: saving settings in the UI writes $cdir/config.tmp and fails. Fix: chown $cuid $cdir (or give a shared group write access)"
    fi
  fi
  getent passwd "$SI_SVC_USER" >/dev/null || [[ -n "${SI_UID:-}" ]] || ((DRY)) || die "user $SI_SVC_USER not found (the container runs as the native service user)"
  command -v journalctl >/dev/null || warn "no journald: set logging driver to local in compose.override.yaml (Q10)"
  log "preflight done"
}

# ---------- environment rendering ----------
render_env() {   # $1 = tag
  local tag="$1" d uid gid tz data
  d="$(derive_binds "$SI_CONFIG")"; data="$(json_get "$d" data)"
  uid="${SI_UID:-$(id -u "$SI_SVC_USER" 2>/dev/null || echo 996)}"; gid="${SI_GID:-$(id -g "$SI_SVC_USER" 2>/dev/null || echo 996)}"
  tz="${SI_TZ:-$(timedatectl show -p Timezone --value 2>/dev/null || true)}"; tz="${tz:-UTC}"
  log "render $SI_HOME/.env (image ${SI_IMAGE:-$DEFAULT_IMAGE}:$tag, uid $uid:$gid, TZ $tz, data $data)"
  if ((DRY)); then return 0; fi
  install -d -m 0755 "$SI_HOME" "$SI_HOME/backups" && chmod 0700 "$SI_HOME/backups"
  install -d -m 0755 -o "$uid" -g "$gid" "$SI_HOME/tmp"
  [[ -f "$SI_HOME/.env" ]] && cp -p "$SI_HOME/.env" "$SI_HOME/.env.prev"
  {
    echo "SI_IMAGE=${SI_IMAGE:-$DEFAULT_IMAGE}"; echo "SI_TAG=$tag"; echo "SI_UID=$uid"; echo "SI_GID=$gid"
    echo "SI_TZ=$tz"; echo "SI_HOME=$SI_HOME"; echo "SI_DATA=$data"
    echo "SI_PREFIX=$SI_PREFIX"; echo "SI_PROJECT=$SI_PROJECT"; echo "SI_CONF_DIR=$SI_CONF_DIR"
    echo "SI_HTTP_PORT=${SI_HTTP_PORT:-$(json_get "$d" http_port)}"; echo "SI_FTP_PORT=${SI_FTP_PORT:-21}"
    echo "SI_LABEL=${SI_PREFIX:-production}"
    # read-only page (2.5.0): kept as set; nothing is written when it was never configured
    local k
    for k in SI_SHARE_PORT SI_SHARE_BIND SI_SHARE_PUBLIC_URL SI_SHARE_TLS_CERT SI_SHARE_TLS_KEY SI_SHARE_RATE_PER_MINUTE SI_SHARE_TRUSTED_PROXY SI_SHARE_ADMIN_HOSTS; do
      [[ -z "${!k:-}" ]] || echo "$k=${!k}"
    done
  } > "$SI_HOME/.env.new"
  mv "$SI_HOME/.env.new" "$SI_HOME/.env"; chmod 0644 "$SI_HOME/.env"
  local extras; extras="$(json_get "$d" extra_binds)"
  if [[ -n "$extras" ]]; then
    { echo "# Rendered by si-docker.sh from $SI_CONFIG: directories outside SI_DATA (same path inside and outside)."
      echo "services:"; echo "  streamscope:"; echo "    volumes:"
      while IFS= read -r p; do echo "      - $p:$p:rslave"; done <<<"$extras"; } > "$SI_HOME/compose.override.yaml"
  else rm -f "$SI_HOME/compose.override.yaml"; fi
}
install_project_files() {
  run install -d -m 0755 "$SI_HOME"
  [[ "$HERE" -ef "$SI_HOME" ]] && return 0        # run from the installed copy: there is nothing newer to copy
  run install -m 0644 "$HERE/compose.yaml" "$SI_HOME/compose.yaml"
  run install -m 0755 "${BASH_SOURCE[0]}" "$SI_HOME/si-docker.sh"
}
install_host_files() {
  if ((TEST)); then log "test mode: host sysctl, /etc/docker/daemon.json and Docker restart are left alone (shared host)"; return 0; fi
  if [[ -f "$HERE/host/90-streamscope.conf" ]]; then
    run install -m 0644 "$HERE/host/90-streamscope.conf" /etc/sysctl.d/90-streamscope.conf
    run sysctl --system >/dev/null
  fi
  if [[ ! -f /etc/docker/daemon.json ]]; then
    run install -d -m 0755 /etc/docker
    run install -m 0644 "$HERE/host/daemon.json" /etc/docker/daemon.json
    warn "wrote /etc/docker/daemon.json (data-root on the data disk): restart Docker before the first image load: systemctl restart docker"
    confirm "restart Docker now?" && run systemctl restart docker
  elif ! diff -q "$HERE/host/daemon.json" /etc/docker/daemon.json >/dev/null 2>&1; then
    warn "/etc/docker/daemon.json exists and differs from host/daemon.json: not overwritten. Diff:"
    diff -u /etc/docker/daemon.json "$HERE/host/daemon.json" || true
  fi
}

# ---------- image ----------
bundle_load() {   # $1 = bundle dir ; sets SI_TAG
  local b="$1"; [[ -d "$b" ]] || die "bundle dir not found: $b"
  cmd_verify_bundle "$b"
  run "$DOCKER" load -i "$b/image.tar.gz"
  if ((DRY)); then return 0; fi
  local want got; want="$(cat "$b/image-id.txt")"; SI_TAG="$(cat "$b/tag.txt")"
  install -d "$SI_HOME"; echo "${SI_IMAGE:-$DEFAULT_IMAGE}:$SI_TAG" >> "$SI_HOME/.images"
  got="$("$DOCKER" image inspect --format '{{.Id}}' "${SI_IMAGE:-$DEFAULT_IMAGE}:$SI_TAG")"
  [[ "$got" == "$want" ]] || die "image id mismatch after load: $got != $want"
}
image_get() {   # $1 = tag, $2 = optional bundle dir
  if [[ -n "${2:-}" ]]; then bundle_load "$2"
  else
    if ! ((DRY)) && "$DOCKER" image inspect "${SI_IMAGE:-$DEFAULT_IMAGE}:$1" >/dev/null 2>&1; then
      log "image ${SI_IMAGE:-$DEFAULT_IMAGE}:$1 is already present locally: not pulling (tags are immutable)"
    else
      log "pulling ${SI_IMAGE:-$DEFAULT_IMAGE}:$1 (a private registry needs docker login first)"
      run "$DOCKER" pull "${SI_IMAGE:-$DEFAULT_IMAGE}:$1"
      ((DRY)) || { install -d "$SI_HOME"; echo "${SI_IMAGE:-$DEFAULT_IMAGE}:$1" >> "$SI_HOME/.images"; }
    fi
  fi
}
cmd_verify_bundle() {
  local b="${1:?bundle dir}"
  if ((DRY)); then log "[dry-run] would verify $b/SHA256SUMS"; return 0; fi
  (cd "$b" && sha256sum -c SHA256SUMS) || die "bundle checksum failed: $b"
}

# ---------- lifecycle ----------
wait_healthy() {
  if ((DRY)); then log "[dry-run] would wait up to ${SI_HEALTH_WAIT}s for container health, then GET /api/status"; return 0; fi
  local i st=none d port
  for ((i = 0; i < SI_HEALTH_WAIT; i += 5)); do
    st="$("$DOCKER" inspect --format '{{.State.Health.Status}}' "$CONTAINER" 2>/dev/null || echo none)"
    [[ "$st" == healthy ]] && break; sleep 5
  done
  [[ "$st" == healthy ]] || { warn "container not healthy after ${SI_HEALTH_WAIT}s (status: $st). Needs /api/healthz (W1)."; return 1; }
  d="$(derive_binds "$SI_CONFIG")"; port="${SI_HTTP_PORT:-$(json_get "$d" http_port)}"
  curl -fsS -m 10 "http://127.0.0.1:${port}/api/status" >/dev/null || { warn "GET /api/status failed"; return 1; }
  log "healthy; HTTP on port $port answers (inputs: check Streams in the UI, gate F1)"
}
native_active() { ((TEST)) && return 1; systemctl is-active --quiet "$SI_NATIVE_UNIT" 2>/dev/null; }
cmd_install() {
  local tag="${SI_TAG:-}" bundle="" migrate="${MIGRATE:-0}"
  while [[ $# -gt 0 ]]; do case "$1" in --tag) tag="$2"; shift 2;; --bundle) bundle="$2"; shift 2;; *) die "unknown option $1";; esac; done
  [[ -n "$tag" || -n "$bundle" ]] || tag="$DEFAULT_TAG"
  load_env
  cmd_preflight
  if ((!migrate)) && native_active; then die "the native service $SI_NATIVE_UNIT is running: use migrate-from-native (or stop it first)"; fi
  install_project_files; install_host_files
  if [[ -n "$bundle" ]]; then bundle_load "$bundle"; tag="${SI_TAG:-$tag}"; else image_get "$tag"; fi
  render_env "$tag"
  if ((migrate)); then
    cmd_backup
    log "stopping native service $SI_NATIVE_UNIT (graceful, up to 90 s) and disabling it (unit file stays)"
    run systemctl stop "$SI_NATIVE_UNIT"; run systemctl disable "$SI_NATIVE_UNIT"
  fi
  compose up -d
  if ! wait_healthy; then
    if ((migrate)); then warn "container failed: reverting to native"; cmd_revert; fi
    die "install did not become healthy"
  fi
  log "done. URL unchanged (port from config.json). Rollback: si-docker.sh revert-to-native"
}
cmd_migrate() { MIGRATE=1 cmd_install "$@"; }
cmd_revert() {
  load_env
  compose down
  run systemctl enable --now "$SI_NATIVE_UNIT"
  log "native service restored (same data paths and uid; if the container ran a newer minor version consider: si-docker.sh restore <backup>)"
}
cmd_upgrade() {
  local tag="" bundle=""
  while [[ $# -gt 0 ]]; do case "$1" in --bundle) bundle="$2"; shift 2;; *) tag="$1"; shift;; esac; done
  [[ -n "$tag" || -n "$bundle" ]] || die "usage: upgrade <tag> | --bundle <dir>"
  load_env; [[ -f "$SI_HOME/.env" ]] || ((DRY)) || die "not installed ($SI_HOME/.env missing)"
  [[ -n "$bundle" ]] && { bundle_load "$bundle"; tag="${SI_TAG:-$tag}"; } || image_get "$tag"
  cmd_backup
  # The compose file belongs to the release (new settings arrive in it): taken from where this script is run, the old one kept.
  if [[ -f "$SI_HOME/compose.yaml" ]]; then run cp -p "$SI_HOME/compose.yaml" "$SI_HOME/compose.yaml.prev"; fi
  install_project_files
  render_env "$tag"            # keeps the old file as .env.prev
  compose up -d
  if ! wait_healthy; then warn "upgrade failed: automatic rollback"; cmd_rollback; die "upgrade to $tag failed and was rolled back"; fi
  log "upgraded to $tag"
}
cmd_rollback() {
  [[ -f "$SI_HOME/.env.prev" ]] || ((DRY)) || die "no $SI_HOME/.env.prev: nothing to roll back to"
  run mv "$SI_HOME/.env" "$SI_HOME/.env.failed"; run mv "$SI_HOME/.env.prev" "$SI_HOME/.env"
  if [[ -f "$SI_HOME/compose.yaml.prev" ]]; then run mv "$SI_HOME/compose.yaml.prev" "$SI_HOME/compose.yaml"; fi
  compose up -d
  wait_healthy || warn "rolled-back container is not healthy: see logs; the pre-upgrade backup is in $SI_HOME/backups/"
  log "rolled back; if the minor versions differ restore the pre-upgrade database: si-docker.sh restore <backup>"
}
SQLITE_BACKUP='import sqlite3,sys
src=sqlite3.connect(sys.argv[1]); dst=sqlite3.connect(sys.argv[2]); src.backup(dst); dst.close(); src.close()'
cmd_backup() {
  local media=0; [[ "${1:-}" == --with-media ]] && media=1
  local d db ts dest; d="$(derive_binds "$SI_CONFIG")"; db="$(json_get "$d" database)"; ts="$(date +%Y%m%d-%H%M%S)"; dest="$SI_HOME/backups/$ts"
  log "backup -> $dest (database via the SQLite online backup API, config, .env; cache is never backed up)"
  run install -d -m 0700 "$SI_HOME/backups" "$dest"
  [[ ! -f "$db" ]] && ! ((DRY)) && die "database not found: $db"
  run python3 -c "$SQLITE_BACKUP" "$db" "$dest/$(basename "$db")"
  run cp -a "$SI_CONF_DIR" "$dest/etc-streamscope"
  # settings the app keeps beside the database: notifications, webhooks, mutes, incident messages, share links, ingest
  local data f; data="$(json_get "$d" data)"
  run install -d -m 0700 "$dest/data-settings"
  for f in "$data"/*.json; do [[ -f "$f" ]] && run cp -p "$f" "$dest/data-settings/"; done
  [[ -f "$SI_HOME/.env" ]] && run cp -p "$SI_HOME/.env" "$dest/env"
  if ((media)); then
    for sub in captures pq uploads evidence; do if ((DRY)) || [[ -d "$data/$sub" ]]; then run rsync -a "$data/$sub" "$dest/media/"; fi; done
  fi
  run chmod -R go-rwx "$dest"
}
cmd_restore() {
  local b="${1:?backup dir}"; [[ -d "$b" ]] || die "backup dir not found: $b"
  load_env
  local d db uid gid; d="$(derive_binds "$SI_CONFIG")"; db="$(json_get "$d" database)"
  uid="${SI_UID:-$(id -u "$SI_SVC_USER" 2>/dev/null || echo 996)}"; gid="${SI_GID:-$(id -g "$SI_SVC_USER" 2>/dev/null || echo 996)}"
  confirm "restore $b over the live database $db and /etc/streamscope? The current database is kept as ${db}.pre-restore" || die "aborted"
  if native_active; then run systemctl stop "$SI_NATIVE_UNIT"; fi
  [[ -f "$SI_HOME/.env" ]] && compose down
  if ((DRY)) || [[ -f "$db" ]]; then run mv "$db" "${db}.pre-restore"; fi
  run rm -f "${db}-wal" "${db}-shm"
  run cp -p "$b/$(basename "$db")" "$db"; run chown "$uid:$gid" "$db"
  [[ -d "$b/etc-streamscope" ]] && run cp -a "$b/etc-streamscope/." "$SI_CONF_DIR/"
  if [[ -d "$b/data-settings" ]]; then             # a backup made before 2.7.2 has none
    local f
    for f in "$b"/data-settings/*.json; do
      [[ -f "$f" ]] || continue
      run cp -p "$f" "$(dirname "$db")/"; run chown "$uid:$gid" "$(dirname "$db")/$(basename "$f")"
    done
  fi
  if [[ -f "$SI_HOME/.env" ]]; then compose up -d; wait_healthy || true; else run systemctl start "$SI_NATIVE_UNIT"; fi
}
cmd_status() { load_env; compose ps; run "$DOCKER" inspect --format 'image={{.Config.Image}} health={{.State.Health.Status}} started={{.State.StartedAt}}' "$CONTAINER"; }
cmd_logs() { if (($#)); then run journalctl -t "$CONTAINER" "$@"; else run journalctl -t "$CONTAINER" -n 200 --no-pager; fi; }
cmd_upload_helper() { run "$HERE/../upload-servers/install.sh" "$@"; }
cmd_reconfigure() { load_env; render_env "${SI_TAG:?SI_TAG missing in .env}"; compose up -d; wait_healthy || true; }

# Remove only what this prefix created: the compose project, containers carrying the label, images this script pulled/loaded
# (recorded in SI_HOME/.images, skipped when another container still uses them), and the SI_HOME directory itself.
# Never touches other containers, networks, volumes, images, sysctl, daemon.json. --purge-data also deletes the test data dir
# (only when it is inside SI_HOME).
cmd_test_cleanup() {
  [[ -n "$SI_PREFIX" ]] || die "refusing to clean up without a prefix: use --test (prefix ${SI_PREFIX:-si-c31-}) or set SI_PREFIX"
  [[ "$SI_HOME" != / && "$SI_HOME" == *"${SI_PREFIX%-}"* ]] || die "SI_HOME ($SI_HOME) does not carry the prefix ${SI_PREFIX%-}: refusing to delete it"
  local purge=0; [[ "${1:-}" == --purge-data ]] && purge=1
  confirm "remove containers labelled $LABEL_KEY=$SI_PREFIX, their recorded images and $SI_HOME?" || die "aborted"
  if [[ -f "$SI_HOME/.env" ]]; then compose down --remove-orphans || true; fi
  if ((DRY)); then
    echo "+ docker ps -aq --filter label=$LABEL_KEY=$SI_PREFIX | xargs -r docker rm -f"
  else
    "$DOCKER" ps -aq --filter "label=$LABEL_KEY=$SI_PREFIX" | xargs -r "$DOCKER" rm -f
    if [[ -f "$SI_HOME/.images" ]]; then
      sort -u "$SI_HOME/.images" | while read -r img; do
        [[ -n "$("$DOCKER" ps -aq --filter "ancestor=$img")" ]] && { warn "image $img still used by another container: kept"; continue; }
        "$DOCKER" image rm "$img" || warn "could not remove $img"
      done
    fi
  fi
  if ((purge)); then run rm -rf "$SI_HOME"
  else run rm -rf "$SI_HOME/compose.yaml" "$SI_HOME/compose.yaml.prev" "$SI_HOME/compose.override.yaml" "$SI_HOME/.env" "$SI_HOME/.env.prev" "$SI_HOME/.env.failed" "$SI_HOME/.images" "$SI_HOME/tmp" "$SI_HOME/si-docker.sh"
    log "kept $SI_HOME/{conf,data,backups}; --purge-data removes $SI_HOME entirely"; fi
}

cmd_offline_bundle() { if ((DRY)); then DRY_RUN=1 "$HERE/make-bundle.sh" "$@"; else "$HERE/make-bundle.sh" "$@"; fi; }

# ---------- benchmark preparation (A/B on a Docker-capable copy of the lab, never the lab itself) ----------
cmd_bench_prep() {
  load_env
  local out="$SI_HOME/bench"; log "bench-prep: output in $out"
  run install -d -m 0755 "$out"
  check "Docker and compose present" "$DOCKER" compose version
  check "native unit $SI_NATIVE_UNIT exists" systemctl cat "$SI_NATIVE_UNIT"
  check "drop_caches is writable (test host only)" test -w /proc/sys/vm/drop_caches
  check "cgroup v2" test -f /sys/fs/cgroup/cgroup.controllers
  if ((!DRY)); then
    {
      echo "date=$(date -Is)"; echo "kernel=$(uname -r)"; echo "cpus=$(nproc)"; echo "docker=$("$DOCKER" version --format '{{.Server.Version}}')"
      echo "image=${SI_IMAGE:-$DEFAULT_IMAGE}:${SI_TAG:-?}"; echo "rmem_max=$(cat /proc/sys/net/core/rmem_max)"
      echo "native_cgroup=/sys/fs/cgroup/system.slice/$SI_NATIVE_UNIT.service"
      echo "container_cgroup=/sys/fs/cgroup/system.slice/docker-<container id>.scope (id: docker inspect -f '{{.Id}}' streamscope)"
      echo "thp=$(cat /sys/kernel/mm/transparent_hugepage/enabled 2>/dev/null || true)"
    } > "$out/env.txt"
  fi
  cat <<EOF
A/B-A/B recipe (one mode at a time; same config.json, same data directory, same monolith version in both modes):
  si-docker.sh bench-switch native   # run workload, collect cpu.stat/memory.peak from the native cgroup
  si-docker.sh bench-switch docker   # run workload, collect from the container cgroup
  repeat once more (native, docker); drop caches before B2/B3/B4:  sync; echo 3 > /proc/sys/vm/drop_caches
Prerequisites to check by hand: native streamscope of the same version installed, 100 GB data disk with a copy of the lab data (without cache),
media NIC on the multicast VLAN, si-loadgen reachable for B1b, other host for B6 (HTTP latency). Environment record: $out/env.txt
EOF
}
cmd_bench_switch() {
  load_env; local mode="${1:?native|docker}"
  case "$mode" in
    native) [[ -f "$SI_HOME/.env" ]] && compose stop; run systemctl start "$SI_NATIVE_UNIT";;
    docker) if native_active; then run systemctl stop "$SI_NATIVE_UNIT"; fi; compose up -d; wait_healthy || true;;
    *) die "native or docker";;
  esac
}

case "$CMD" in
  preflight) load_env; cmd_preflight;;
  install) cmd_install "$@";;
  migrate-from-native) cmd_migrate "$@";;
  revert-to-native) cmd_revert;;
  upgrade) cmd_upgrade "$@";;
  rollback) load_env; cmd_rollback;;
  backup) load_env; cmd_backup "$@";;
  restore) cmd_restore "$@";;
  status) cmd_status;;
  logs) cmd_logs "$@";;
  start) load_env; compose up -d;;
  stop) load_env; compose stop;;
  reconfigure) cmd_reconfigure;;
  upload-helper) cmd_upload_helper "$@";;
  verify-bundle) cmd_verify_bundle "$@";;
  offline-bundle) cmd_offline_bundle "$@";;
  bench-prep) cmd_bench_prep;;
  bench-switch) cmd_bench_switch "$@";;
  test-cleanup) cmd_test_cleanup "$@";;
  derive-binds) derive_binds "$@";;
  ""|help) sed -n '2,40p' "${BASH_SOURCE[0]}";;
  *) echo "unknown command: $CMD (try --help)" >&2; exit 2;;
esac
