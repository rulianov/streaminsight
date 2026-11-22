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

render() {
  for meta in "$ACC"/*.meta; do
    [ -f "$meta" ] || continue
    name="$(basename "$meta" .meta)"
    case "$name" in *[!a-z0-9-]*|"") continue ;; esac
    user="siup-$name"
    protocols="$(cut -d';' -f1 "$meta")"; locked="$(cut -d';' -f2 "$meta")"
    case ",$protocols," in *,sftp,*) ;; *) continue ;; esac
    id "$user" >/dev/null 2>&1 || useradd -M -d /srv/upload -s /usr/sbin/nologin -g si -G siup-sftp "$user"
    if [ -f "$ACC/$name.passwd" ]; then usermod -p "$(cat "$ACC/$name.passwd")" "$user"; fi
    if [ "$locked" = 1 ]; then usermod -L -e 1 "$user"; else usermod -e '' "$user"; usermod -U "$user" 2>/dev/null || true; fi
    if [ -f "$ACC/$name.keys" ]; then install -m 0644 "$ACC/$name.keys" "$RUN/keys/$user"; else rm -f "$RUN/keys/$user"; fi
  done
  # accounts removed from the Secret
  for user in $(getent group siup-sftp | cut -d: -f4 | tr ',' ' '); do
    [ -f "$ACC/${user#siup-}.meta" ] || { userdel "$user" 2>/dev/null || true; rm -f "$RUN/keys/$user"; }
  done
}
render
sum() { cat "$ACC"/* 2>/dev/null | sha256sum; }
last="$(sum)"
( while sleep 30; do now="$(sum)"; [ "$now" = "$last" ] || { render; last="$now"; echo "accounts re-rendered"; }; done ) &
exec /usr/sbin/sshd -D -e -f "$RUN/sshd_config"
