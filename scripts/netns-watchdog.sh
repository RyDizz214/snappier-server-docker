#!/usr/bin/env bash
# Keeps containers attached to their gluetun's network.
#
# Containers with network_mode "container:<gluetun>" lose all networking when
# gluetun is recreated (new ID, they stay pinned to the old one) or restarted
# (same ID, new network namespace). Each gluetun named on the command line is
# checked at start, whenever it starts, and every five minutes. Only containers
# of the same compose project are touched.
set -uo pipefail
(( $# )) || { echo "usage: $0 <gluetun-container>..." >&2; exit 64; }

log() { printf '%s [netns-watchdog] %s\n' "$(date -Is)" "$*"; }
field() { docker inspect -f "$2" "$1" 2>/dev/null; }
netns() { local pid; pid=$(field "$1" '{{.State.Pid}}') && [[ "$pid" -gt 0 ]] && readlink "/proc/$pid/ns/net"; }

siblings() {  # <gluetun>
  local proj; proj=$(field "$1" '{{index .Config.Labels "com.docker.compose.project"}}')
  [[ -n "$proj" ]] || return 0
  docker ps -a --filter "label=com.docker.compose.project=$proj" --format '{{.Names}}' | while read -r name; do
    [[ "$name" != "$1" && "$(field "$name" '{{.HostConfig.NetworkMode}}')" == container:* ]] && echo "$name"
  done
}

# Prints "recreate", "restart" or nothing.
drift() {  # <gluetun> <sibling>
  local gid pin a b
  gid=$(field "$1" '{{.Id}}') || return 0
  pin=$(field "$2" '{{.HostConfig.NetworkMode}}') || return 0
  if [[ "$pin" != "container:$gid" ]]; then echo recreate; return; fi
  # Not running means nothing to compare: starting it will attach correctly.
  a=$(netns "$1") && b=$(netns "$2") && [[ "$a" != "$b" ]] && echo restart
  return 0
}

wait_healthy() {  # <gluetun>
  local _; for _ in $(seq 60); do
    [[ "$(field "$1" '{{.State.Health.Status}}')" == healthy ]] && return 0
    sleep 2
  done
  log "WARN: $1 not healthy after 120s, continuing anyway"
}

reconcile() {  # <gluetun>
  local s act dir svc
  while read -r s; do
    [[ -n "$(drift "$1" "$s")" ]] || continue
    wait_healthy "$1"; sleep "${SETTLE:-5}"
    act=$(drift "$1" "$s")   # compose or Watchtower may have fixed it meanwhile
    case "$act" in
      recreate)
        dir=$(field "$s" '{{index .Config.Labels "com.docker.compose.project.working_dir"}}')
        svc=$(field "$s" '{{index .Config.Labels "com.docker.compose.service"}}')
        log "$s is pinned to an old $1, recreating it"
        ( cd "$dir" && docker compose up -d --no-deps "$svc" ) 2>&1 || log "ERROR: could not recreate $s" ;;
      restart)
        log "$s is in an old network namespace of $1, restarting it"
        docker restart "$s" >/dev/null || log "ERROR: could not restart $s" ;;
      *) log "$s was already reattached to $1" ;;
    esac
  done < <(siblings "$1")
}

filters=(); for g in "$@"; do filters+=(--filter "container=$g"); reconcile "$g"; done
log "watching: $*"
while :; do
  exec 3< <(exec docker events "${filters[@]}" --filter event=start --format '{{.Actor.Attributes.name}}')
  while :; do
    if read -r -t 300 -u 3 name; then log "$name started"; reconcile "$name"
    elif (( $? > 128 )); then for g in "$@"; do reconcile "$g"; done
    else break; fi   # docker events ended (daemon restart)
  done
  exec 3<&-; sleep 5
done
