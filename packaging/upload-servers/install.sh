#!/usr/bin/env bash
# StreamInsight upload servers: one-time host install (cycle 20 W9, design 6A.8). Run by an ADMIN as root, never by the app.
# Idempotent; prints every change. Every protocol stays OFF until it is enabled in Admin > Upload servers.
#
#   sudo ./install.sh [--protocols sftp,ftp,smb,nfs] [--inbox DIR] [--networks CIDR,CIDR] [--venv DIR]
#                     [--user streamscope] [--no-rpms] [--no-pip] [--force-policy]
#   sudo ./install.sh --remove      # disable every protocol, remove accounts, files, units and the SELinux rule (RPMs stay)
#
# Installs: RPMs per protocol (smb: samba samba-common-tools policycoreutils-python-utils; nfs: nfs-utils), pip pyftpdlib and
# pyOpenSSL into the app venv (as the service user), /usr/local/libexec/streamscope-upload-servers (root:root 0755),
# /etc/systemd/system/streamscope-upload-servers.{path,service}, /etc/streamscope-helper/policy.json (root:root 0644),
# groups siup-sftp and siup-smb, /srv/streamscope-upload (root:root 0755), /etc/ssh/streamscope_keys (root:root 0755),
# <inbox>/{references,encodes,other} (2775 service user). Enables only the .path unit. No change to streamscope.service.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
PROTOCOLS="sftp,ftp,smb,nfs"
INBOX="/tsanalyser/lib/streamscope/pq/inbox"
NETWORKS="10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"
VENV="/opt/streamscope/venv"
SVC_USER="streamscope"
RPMS=1 PIP=1 FORCE_POLICY=0 REMOVE=0
HELPER=/usr/local/libexec/streamscope-upload-servers
POLICY_DIR=/etc/streamscope-helper
UNIT_DIR=/etc/systemd/system

while [ $# -gt 0 ]; do
  case "$1" in
    --protocols) PROTOCOLS="$2"; shift 2 ;;
    --inbox) INBOX="${2%/}"; shift 2 ;;
    --networks) NETWORKS="$2"; shift 2 ;;
    --venv) VENV="$2"; shift 2 ;;
    --user) SVC_USER="$2"; shift 2 ;;
    --no-rpms) RPMS=0; shift ;;
    --no-pip) PIP=0; shift ;;
    --force-policy) FORCE_POLICY=1; shift ;;
    --remove) REMOVE=1; shift ;;
    -h|--help) sed -n '2,15p' "$0"; exit 0 ;;
    *) echo "unknown option $1" >&2; exit 2 ;;
  esac
done

[ "$(id -u)" = 0 ] || { echo "run as root" >&2; exit 2; }
say() { echo "+ $*"; }
has() { case ",$PROTOCOLS," in *",$1,"*) return 0 ;; *) return 1 ;; esac; }

if [ "$REMOVE" = 1 ]; then
  if [ -x "$HELPER" ] && [ -f "$POLICY_DIR/policy.json" ]; then
    say "helper --disable-all (protocols off, upload accounts removed)"
    /usr/bin/python3 -I "$HELPER" --disable-all || echo "warning: helper reported errors (see above)"
  fi
  for unit in streamscope-upload-servers.path streamscope-upload-servers.service; do
    systemctl disable --now "$unit" 2>/dev/null && say "disabled $unit" || true
    rm -f "$UNIT_DIR/$unit" && say "removed $UNIT_DIR/$unit"
  done
  systemctl daemon-reload
  if command -v semanage >/dev/null && [ -f "$POLICY_DIR/policy.json" ]; then
    INBOX_P="$(/usr/bin/python3 -I -c 'import json,sys;print(json.load(open(sys.argv[1]))["inbox"])' "$POLICY_DIR/policy.json")"
    semanage fcontext -d "${INBOX_P}(/.*)?" 2>/dev/null && say "removed SELinux label rule for $INBOX_P" || true
    restorecon -R "$INBOX_P" 2>/dev/null || true
  fi
  rm -f "$HELPER" && say "removed $HELPER"
  rm -rf "$POLICY_DIR" && say "removed $POLICY_DIR"
  for f in /etc/samba/streamscope.conf /etc/samba/streamscope-global.conf /etc/exports.d/streamscope.exports \
           /etc/ssh/sshd_config.d/40-streamscope-upload.conf; do
    [ -e "$f" ] && rm -f "$f" && say "removed $f" || true
  done
  if [ -f /etc/samba/smb.conf ]; then
    sed -i '/^[[:space:]]*include = \/etc\/samba\/streamscope\(-global\)\?\.conf$/d' /etc/samba/smb.conf && say "smb.conf include lines removed"
  fi
  rmdir /etc/ssh/streamscope_keys 2>/dev/null && say "removed /etc/ssh/streamscope_keys" || true
  rmdir /srv/streamscope-upload/inbox /srv/streamscope-upload 2>/dev/null && say "removed /srv/streamscope-upload" || true
  for g in siup-sftp siup-smb; do getent group "$g" >/dev/null && groupdel "$g" && say "removed group $g" || true; done
  rm -f /etc/streamscope/upload-servers.secrets.json
  echo "done. RPMs and pip packages were left installed; the inbox and its files were not touched."
  exit 0
fi

id "$SVC_USER" >/dev/null 2>&1 || { echo "service user $SVC_USER not found" >&2; exit 1; }
UID_S="$(id -u "$SVC_USER")"; GID_S="$(id -g "$SVC_USER")"
for p in ${PROTOCOLS//,/ }; do case "$p" in sftp|ftp|smb|nfs) ;; *) echo "unknown protocol $p" >&2; exit 2 ;; esac; done

# 1. packages
if [ "$RPMS" = 1 ]; then
  PKGS=()
  has smb && PKGS+=(samba samba-common-tools policycoreutils-python-utils)
  has nfs && PKGS+=(nfs-utils)
  has sftp && PKGS+=(openssh-server)
  if [ ${#PKGS[@]} -gt 0 ]; then say "dnf install -y ${PKGS[*]}"; dnf install -y "${PKGS[@]}"; fi
fi
if [ "$PIP" = 1 ] && has ftp; then
  say "pip install pyftpdlib pyOpenSSL into $VENV (as $SVC_USER)"
  runuser -u "$SVC_USER" -- "$VENV/bin/pip" install --disable-pip-version-check 'pyftpdlib>=2,<3' 'pyOpenSSL>=24'
fi

# 2. helper and units (root-owned, outside the app's writable paths)
install -d -o root -g root -m 0755 /usr/local/libexec
install -o root -g root -m 0755 "$HERE/streamscope-upload-servers" "$HELPER" && say "installed $HELPER"
install -o root -g root -m 0644 "$HERE/streamscope-upload-servers.path" "$UNIT_DIR/" && say "installed .path unit"
install -o root -g root -m 0644 "$HERE/streamscope-upload-servers.service" "$UNIT_DIR/" && say "installed .service unit"

# 3. policy (kept on re-runs unless --force-policy)
install -d -o root -g root -m 0755 "$POLICY_DIR"
if [ ! -f "$POLICY_DIR/policy.json" ] || [ "$FORCE_POLICY" = 1 ]; then
  MANAGE_SMB=true; MANAGE_NFS=true
  # Do not take over daemons that already serve other shares or exports on this host.
  if [ -f /etc/samba/smb.conf ] && grep -Eq '^\s*\[[^]]+\]' /etc/samba/smb.conf \
     && grep -Ev '^\s*\[(global|homes|printers|print\$)\]' /etc/samba/smb.conf | grep -Eq '^\s*\[[^]]+\]'; then MANAGE_SMB=false; fi
  if [ -s /etc/exports ] || ls /etc/exports.d/*.exports 2>/dev/null | grep -vq streamscope; then MANAGE_NFS=false; fi
  /usr/bin/python3 -I - "$POLICY_DIR/policy.json" "$INBOX" "$PROTOCOLS" "$NETWORKS" "$SVC_USER" "$UID_S" "$GID_S" \
    "$MANAGE_SMB" "$MANAGE_NFS" <<'PY'
import json, os, sys
path, inbox, protocols, networks, user, uid, gid, msmb, mnfs = sys.argv[1:]
policy = {"helper_version": "1.0", "inbox": inbox, "protocols": [p for p in protocols.split(",") if p],
          "max_accounts": 8, "account_prefix": "siup-", "sftp_group": "siup-sftp", "smb_group": "siup-smb",
          "allowed_networks_max": [n for n in networks.split(",") if n],
          "manage_units": {"sftp": False, "smb": msmb == "true", "nfs": mnfs == "true"},
          "firewall": "auto", "service_user": user, "uid": int(uid), "gid": int(gid)}
fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
with os.fdopen(fd, "w") as f:
    json.dump(policy, f, indent=1)
os.replace(path + ".tmp", path)
PY
  chown root:root "$POLICY_DIR/policy.json"; chmod 0644 "$POLICY_DIR/policy.json"
  say "wrote $POLICY_DIR/policy.json (protocols $PROTOCOLS, networks $NETWORKS, smb owned $MANAGE_SMB, nfs owned $MANAGE_NFS)"
else
  echo "  keeping existing $POLICY_DIR/policy.json (use --force-policy to rewrite)"
fi

# 4. groups, chroot, key folder, inbox
for g in siup-sftp siup-smb; do getent group "$g" >/dev/null || { groupadd -r "$g"; say "created group $g"; }; done
install -d -o root -g root -m 0755 /srv/streamscope-upload /srv/streamscope-upload/inbox /etc/ssh/streamscope_keys
for d in "$INBOX" "$INBOX/references" "$INBOX/encodes" "$INBOX/other"; do
  install -d -o "$SVC_USER" -g "$SVC_USER" -m 2775 "$d"
done
say "inbox $INBOX ready (2775 $SVC_USER)"

# 5. units: only the path unit is enabled; no daemon starts and no port opens until a protocol is enabled in Admin
systemctl daemon-reload
systemctl enable --now streamscope-upload-servers.path && say "enabled streamscope-upload-servers.path"
systemctl start streamscope-upload-servers.service || echo "warning: first helper run reported an error (status below)"
cat /run/streamscope-upload-servers/status.json 2>/dev/null || true
echo
echo "done. Restart is NOT needed for streamscope.service; open Admin > Upload servers to enable a protocol."
