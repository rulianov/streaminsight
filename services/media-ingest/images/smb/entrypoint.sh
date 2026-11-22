#!/bin/sh
# Render SMB accounts from the mounted Secret (/etc/si-accounts: <name>.meta "protocols;locked;subfolder", <name>.ntlm NT hash)
# and run smbd in the foreground. Files are written as uid 10001 (force user), the same user as media-ingest.
set -eu
ACC=/etc/si-accounts
CONF=/run/si/smb.conf
mkdir -p /run/si /var/lib/samba/private /var/cache/samba /var/log/samba
cat > "$CONF" <<EOF
[global]
    server role = standalone server
    security = user
    map to guest = Never
    server min protocol = SMB3
    smb ports = 445
    passdb backend = tdbsam:/var/lib/samba/private/passdb.tdb
    load printers = no
    printing = bsd
    disable spoolss = yes
    disable netbios = yes
    log file = /dev/stdout
    pid directory = /run/si
    lock directory = /run/si
    state directory = /var/lib/samba
    cache directory = /var/cache/samba
[pq-inbox]
    path = /srv/upload/inbox
    read only = no
    valid users = @siup-smb
    force user = si
    force group = si
    create mask = 0664
    directory mask = 2775
    hosts allow = ${SMB_HOSTS_ALLOW:-10.0.0.0/8 172.16.0.0/12 192.168.0.0/16}
    hosts deny = ALL
    smb encrypt = ${SMB_ENCRYPT:-desired}
    follow symlinks = no
    wide links = no
EOF

render() {
  for meta in "$ACC"/*.meta; do
    [ -f "$meta" ] || continue
    name="$(basename "$meta" .meta)"
    case "$name" in *[!a-z0-9-]*|"") continue ;; esac
    user="siup-$name"
    protocols="$(cut -d';' -f1 "$meta")"; locked="$(cut -d';' -f2 "$meta")"
    case ",$protocols," in *,smb,*) ;; *) continue ;; esac
    [ -f "$ACC/$name.ntlm" ] || continue
    id "$user" >/dev/null 2>&1 || useradd -M -s /usr/sbin/nologin -g siup-smb "$user"
    if ! pdbedit -s "$CONF" -u "$user" >/dev/null 2>&1; then
      rnd="$(head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n')"
      printf '%s\n%s\n' "$rnd" "$rnd" | pdbedit -s "$CONF" -a -t -u "$user" >/dev/null
    fi
    pdbedit -s "$CONF" -u "$user" --set-nt-hash="$(cat "$ACC/$name.ntlm")" >/dev/null
    if [ "$locked" = 1 ]; then pdbedit -s "$CONF" -u "$user" -c "[D]" >/dev/null; else pdbedit -s "$CONF" -u "$user" -c "[U]" >/dev/null; fi
  done
  for user in $(pdbedit -s "$CONF" -L 2>/dev/null | cut -d: -f1); do
    case "$user" in siup-*) [ -f "$ACC/${user#siup-}.meta" ] || { pdbedit -s "$CONF" -x -u "$user" >/dev/null; userdel "$user" 2>/dev/null || true; } ;; esac
  done
}
render
sum() { cat "$ACC"/* 2>/dev/null | sha256sum; }
last="$(sum)"
( while sleep 30; do now="$(sum)"; [ "$now" = "$last" ] || { render; last="$now"; echo "accounts re-rendered"; }; done ) &
exec smbd --foreground --no-process-group --debug-stdout -s "$CONF"
