#!/usr/bin/env bash
# Cycle 31 benchmark mode control on the shared test host (198.51.100.59). Everything is prefixed si-c31-.
#   ctl.sh stop                         stop both modes (nothing else is touched)
#   ctl.sh prep <native|docker> <per_port> [ports...]   fresh data dir + config.json for that mode (http 18081 native, 18080 docker)
#   ctl.sh start <native|docker>        start that mode (one at a time)
#   ctl.sh cgroup <native|docker>       print the cgroup path of the running mode
set -euo pipefail
B=/opt/si-c31
UID_=5931
UNIT=si-c31-native
cmd="${1:?}"; shift || true

stop_all() {
  systemctl stop "$UNIT" 2>/dev/null || true
  systemctl reset-failed "$UNIT" 2>/dev/null || true
  if docker inspect si-c31-streamscope >/dev/null 2>&1; then (cd "$B/ctx" && SI_UID=$UID_ SI_GID=$UID_ ./si-docker.sh --test stop >/dev/null 2>&1) || docker stop -t 60 si-c31-streamscope >/dev/null; fi
}
case "$cmd" in
  stop) stop_all;;
  prep)
    mode="$1"; per="$2"; shift 2
    stop_all
    rm -rf "$B/data" "$B/tmp"; install -d -o $UID_ -g $UID_ "$B/data" "$B/tmp"
    port=18080; [[ "$mode" == native ]] && port=18081
    python3 "$B/mkconfig.py" "$B/conf/config.json" "$port" "$per" "$@"
    chown $UID_:$UID_ "$B/conf/config.json";;
  start)
    mode="$1"
    stop_all
    if [[ "$mode" == docker ]]; then
      (cd "$B/ctx" && SI_UID=$UID_ SI_GID=$UID_ ./si-docker.sh --test start >/dev/null 2>&1)
    else
      R=$B/native/rootfs
      mkdir -p "$R/opt/si-c31/data" "$R/etc/streamscope"
      systemd-run --quiet --unit "$UNIT" --description="si-c31 native control" \
        -p Type=exec -p RootDirectory="$R" -p MountAPIVFS=yes \
        -p BindPaths="$B/conf:/etc/streamscope $B/data:/opt/si-c31/data $B/tmp:/tmp" \
        -p BindReadOnlyPaths="/etc/localtime:/etc/localtime" \
        -p User=$UID_ -p Group=$UID_ -p LimitNOFILE=65536:524288 -p CPUAccounting=yes -p MemoryAccounting=yes -p IOAccounting=yes \
        -p TimeoutStopSec=90 -p KillMode=mixed \
        -E TZ=UTC -E HOME=/tmp -E XDG_CACHE_HOME=/tmp/.cache -E PYTHONUNBUFFERED=1 -E PYTHONDONTWRITEBYTECODE=1 \
        -E PATH=/opt/venv/bin:/usr/local/bin:/usr/bin:/bin \
        /opt/venv/bin/streamscope --config /etc/streamscope/config.json
    fi;;
  cgroup)
    if [[ "$1" == docker ]]; then id=$(docker inspect -f '{{.Id}}' si-c31-streamscope); echo "/sys/fs/cgroup/system.slice/docker-$id.scope"
    else echo "/sys/fs/cgroup/system.slice/$UNIT.service"; fi;;
  *) echo "usage"; exit 2;;
esac
