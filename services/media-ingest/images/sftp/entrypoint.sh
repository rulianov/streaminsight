#!/bin/sh
# Render upload accounts from the mounted Secret (/etc/si-accounts: <name>.meta "protocols;locked;subfolder",
# <name>.passwd SHA-512 crypt, <name>.keys public keys) and run sshd with internal-sftp in a chroot. Re-renders when the
# Secret changes (kubelet sync). Host keys come from the Secret mounted at /etc/si-hostkeys (stable fingerprints) or
# are generated once into /run/si (they then change with every pod start; the chart value hostKeySecret avoids that).
set -eu
ACC=/etc/si-accounts
RUN=/run/si
PORT="${SFTP_PORT:-2222}"
mkdir -p "$RUN/keys" && chmod 0755 "$RUN" "$RUN/keys"

if ls /etc/si-hostkeys/ssh_host_*_key >/dev/null 2>&1; then
  for k in /etc/si-hostkeys/ssh_host_*_key; do install -m 0600 "$k" "$RUN/$(basename "$k")"; done
else
  [ -f "$RUN/ssh_host_ed25519_key" ] || ssh-keygen -q -t ed25519 -N '' -f "$RUN/ssh_host_ed25519_key"
fi

cat > "$RUN/sshd_config" <<EOF
Port $PORT
HostKey $RUN/ssh_host_ed25519_key
PidFile $RUN/sshd.pid
UsePAM no
PermitRootLogin no
PasswordAuthentication ${SFTP_PASSWORD_AUTH:-yes}
KbdInteractiveAuthentication no
AuthorizedKeysFile $RUN/keys/%u
AllowGroups siup-sftp
Subsystem sftp internal-sftp
Match Group siup-sftp
    ChrootDirectory /srv/upload
    ForceCommand internal-sftp -u 0002 -d /inbox
    AllowTcpForwarding no
    AllowAgentForwarding no
    AllowStreamLocalForwarding no
    PermitTunnel no
    X11Forwarding no
    PermitTTY no
EOF

# An account that is gone (or lost SFTP): no keys, no user; while a session keeps the user, lock it
drop() {
  rm -f "$RUN/keys/$1"
  userdel "$1" 2>/dev/null || usermod -p '!' -e 1 "$1" 2>/dev/null || true
}

render() {
  for meta in "$ACC"/*.meta; do
    [ -f "$meta" ] || continue
    name="$(basename "$meta" .meta)"
    case "$name" in *[!a-z0-9-]*|"") continue ;; esac
    user="siup-$name"
    protocols="$(cut -d';' -f1 "$meta")"; locked="$(cut -d';' -f2 "$meta")"
    case ",$protocols," in *,sftp,*) ;; *) if id "$user" >/dev/null 2>&1; then drop "$user"; fi; continue ;; esac
    id "$user" >/dev/null 2>&1 || useradd -M -d /srv/upload -s /usr/sbin/nologin -g si -G siup-sftp "$user"
    # "*" = no password works, but the account is not locked (sshd refuses "!", the useradd default, even for keys)
    hash='*'
    if [ -f "$ACC/$name.passwd" ]; then hash="$(cat "$ACC/$name.passwd")"; fi
    if [ "$locked" = 1 ]; then usermod -p "!$hash" -e 1 "$user"; else usermod -p "$hash" -e '' "$user"; fi
    if [ -f "$ACC/$name.keys" ]; then install -m 0644 "$ACC/$name.keys" "$RUN/keys/$user"; else rm -f "$RUN/keys/$user"; fi
  done
  # accounts removed from the Secret
  for user in $(getent group siup-sftp | cut -d: -f4 | tr ',' ' '); do
    [ -f "$ACC/${user#siup-}.meta" ] || drop "$user"
  done
}
render
sum() { cat "$ACC"/* 2>/dev/null | sha256sum; }
last="$(sum)"
( while sleep 30; do now="$(sum)"; [ "$now" = "$last" ] || { render; last="$now"; echo "accounts re-rendered"; }; done ) &
exec /usr/sbin/sshd -D -e -f "$RUN/sshd_config"
