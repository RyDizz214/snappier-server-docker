#!/usr/bin/env bash
set -euo pipefail

log(){ printf "[entrypoint] %s %s\n" "$(date -u +%FT%TZ)" "$*"; }

# -----------------------------
# Core env (with sane defaults)
# -----------------------------
PORT="${PORT:-8000}"
HOST="${HOST:-0.0.0.0}"
TZ="${TZ:-America/New_York}"

ENABLE_EPG="${ENABLE_EPG:-0}"
EPG_URL="${EPG_URL:-}"
# Support both EPG_URLS_JSON and legacy EPG_URLS
EPG_URLS_JSON="${EPG_URLS_JSON:-${EPG_URLS:-}}"
EPG_INTERVAL_HOURS="${EPG_INTERVAL_HOURS:-${EPG_REFRESH_INTERVAL:-24}}"

ENABLE_REMUX="${ENABLE_REMUX:-0}"
DOWNLOAD_SPEED_LIMIT_MBS="${DOWNLOAD_SPEED_LIMIT_MBS:-0}"

RECORDINGS_DIR="${RECORDINGS_DIR:-/root/SnappierServer/Recordings}"
MOVIES_DIR="${MOVIES_DIR:-/root/SnappierServer/Movies}"
SERIES_DIR="${SERIES_DIR:-/root/SnappierServer/TVSeries}"

SNAP_LOG_FILE="${SNAP_LOG_FILE:-/root/SnappierServer/server.log}"
EPG_CACHE="${EPG_CACHE:-/root/SnappierServer/epg/epg_cache.json}"
SCHEDULES="${SCHEDULES:-/root/SnappierServer/Recordings/schedules.json}"

# Notify (FastAPI webhook)
NOTIFICATION_HTTP_PORT="${NOTIFICATION_HTTP_PORT:-9080}"
NOTIFICATION_BIND="${NOTIFICATION_BIND:-0.0.0.0}"

# Health monitor helpers
HEALTH_INTERVAL_SEC="${HEALTH_INTERVAL_SEC:-30}"
HEALTH_ENDPOINT="${HEALTH_ENDPOINT:-/serverStats}"
SNAPPY_API_BASE="${SNAPPY_API_BASE:-https://127.0.0.1:8000}"

LOG_ROOT="${LOG_ROOT:-/logs}"

# API token
SNAPPIER_API_TOKEN="${SNAPPIER_API_TOKEN:-}"

# -----------------------------
# Configure timezone dynamically
# -----------------------------
if [ -n "${TZ}" ] && [ -f "/usr/share/zoneinfo/${TZ}" ]; then
  log "Setting timezone to ${TZ}"
  ln -sf "/usr/share/zoneinfo/${TZ}" /etc/localtime
  echo "${TZ}" > /etc/timezone
else
  log "Warning: Invalid or missing TZ=${TZ}, using container default"
fi


# Layout / directories
# -----------------------------
mkdir -p "${LOG_ROOT}" /root/SnappierServer/epg /root/SnappierServer/logs || true
mkdir -p "${RECORDINGS_DIR}" "${MOVIES_DIR}" "${SERIES_DIR}" || true

# -----------------------------
# Persist API token into config.json
# -----------------------------
CONFIG_FILE="/root/SnappierServer/config.json"
if [[ ! -f "${CONFIG_FILE}" ]]; then
  echo '{}' > "${CONFIG_FILE}"
fi
# If it cannot be parsed, bring back the copy from the last good start. Writing
# a fresh file here would quietly drop every other setting, and leaving it would
# make the CLI refuse to start. The copy lives in logs/ because config.json is
# mounted as a single file.
CONFIG_BACKUP="/root/SnappierServer/logs/.config.json.last-good"
SNAPPIER_API_TOKEN="${SNAPPIER_API_TOKEN}" python3 - "${CONFIG_FILE}" "${CONFIG_BACKUP}" <<'PY' || log "WARN: config.json check failed"
import json, os, shutil, sys, time
path, backup = sys.argv[1:3]

def say(msg):
    print(f"[entrypoint] {msg}", flush=True)

def load(p):
    with open(p, encoding="utf-8") as f:
        cfg = json.load(f)
    if not isinstance(cfg, dict):
        raise ValueError("not a JSON object")
    return cfg

def private_write(p, text):
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(p, 0o600)

try:
    cfg, dirty = load(path), False
except ValueError as e:
    say(f"ERROR: config.json is not valid JSON ({e})")
    with open(path, encoding="utf-8", errors="replace") as f:
        private_write(f"{backup}.corrupt-{time.strftime('%Y%m%d-%H%M%S')}", f.read())
    try:
        cfg, dirty = load(backup), True
        say("Restored config.json from the last good copy; the broken file is kept in logs/")
    except (OSError, ValueError):
        if os.path.getsize(path):
            say("ERROR: no good copy to restore; leaving config.json as it is")
            raise SystemExit
        cfg, dirty = {}, True  # an empty file made for the mount: first start

token = os.environ.get("SNAPPIER_API_TOKEN")
if token and cfg.get("api_token") != token:
    cfg["api_token"], dirty = token, True
    say("API token written to config.json")
text = json.dumps(cfg, indent=2)
if dirty:
    with open(path, "w", encoding="utf-8") as f:  # in place: a mounted file cannot be replaced
        f.write(text)
private_write(backup, text)
PY

# -----------------------------
# Pretty banner
# -----------------------------
log "==================================="
log "Snappier starting with:"
log "  PORT=${PORT}  HOST=${HOST}  TZ=${TZ}"
log "  ENABLE_EPG=${ENABLE_EPG}  INTERVAL=${EPG_INTERVAL_HOURS}"
if [[ -n "${EPG_URLS_JSON}" ]]; then
  log "  EPG_URLS_JSON: present"
elif [[ -n "${EPG_URL}" ]]; then
  log "  EPG_URL: ${EPG_URL}"
else
  log "  EPG: disabled or no sources"
fi
log "  ENABLE_REMUX=${ENABLE_REMUX}  SPEED_LIMIT=${DOWNLOAD_SPEED_LIMIT_MBS} MB/s"
log "  RECORDINGS=${RECORDINGS_DIR}"
log "  MOVIES=${MOVIES_DIR}"
log "  SERIES=${SERIES_DIR}"
log "  LOG=${SNAP_LOG_FILE}"
log "==================================="

# -----------------------------
# Helpers: Notify webhook
# -----------------------------
# Keep a helper running. Without this a crashed one stays away, unnoticed, until
# the next container start. Its own session lets us end what it leaves behind:
# orphaned uvicorn workers would keep the port busy.
supervise () {  # <name> <command...>
  local name="$1"; shift
  (
    delay=5
    while :; do
      began=$SECONDS
      rc=0
      setsid "$@" >>"${LOG_ROOT}/${name}.log" 2>&1 & pid=$!
      wait "$pid" || rc=$?
      kill -9 -- "-$pid" 2>/dev/null || true
      (( SECONDS - began < 600 )) || delay=5
      log "WARN: ${name} stopped (exit ${rc}); starting it again in ${delay}s"
      sleep "$delay"
      delay=$(( delay * 2 < 60 ? delay * 2 : 60 ))
    done
  ) &
}

start_notify () {
  # Port 0 disables notify entirely
  [[ "${NOTIFICATION_HTTP_PORT}" == "0" ]] && { log "notify disabled (port=0)"; return; }

  : > "${LOG_ROOT}/notify.log" || true
  log "starting notify_webhook on ${NOTIFICATION_BIND}:${NOTIFICATION_HTTP_PORT} ..."
  export NOTIFICATION_HTTP_BIND="${NOTIFICATION_BIND}"
  export WEBHOOK_LOG_LEVEL="${WEBHOOK_LOG_LEVEL:-DEBUG}"
  supervise notify uvicorn --app-dir=/opt/notify \
    --host="${NOTIFICATION_BIND}" \
    --port="${NOTIFICATION_HTTP_PORT}" \
    --workers=2 \
    --timeout-keep-alive=30 \
    --log-level=info \
    enhanced_webhook:app

  local tries
  for tries in {1..90}; do
    if curl -fsS -m 2 "http://${NOTIFICATION_BIND}:${NOTIFICATION_HTTP_PORT}/health" >/dev/null 2>&1; then
      log "notify_webhook is up"
      return
    fi
    sleep 0.5
  done
  log "WARN: notify_webhook did not come up; recent log lines:"
  tail -n 200 "${LOG_ROOT}/notify.log" || true
}

# -----------------------------
# Helpers: other background jobs
# -----------------------------
start_helpers () {
  log "Starting health_watcher, metadata_fixer and log_monitor ..."
  supervise health_watcher python3 -u /opt/scripts/health_watcher.py
  # Completes channel, logo, description and times in the .meta.json files
  supervise metadata_fixer python3 -u /opt/scripts/metadata_fixer.py

  # Reads the CLI's log and posts to notify_webhook
  if [[ "${NOTIFICATION_HTTP_PORT}" != "0" ]]; then
    local notify_host="127.0.0.1"
    if [[ "${NOTIFICATION_BIND}" =~ ^(127\.0\.0\.1|localhost)$ ]]; then
      notify_host="${NOTIFICATION_BIND}"
    fi
    supervise log_monitor env \
      NOTIFY_URL="http://${notify_host}:${NOTIFICATION_HTTP_PORT}/notify" \
      LOG_DIR="${LOG_ROOT}" LOG="${SNAP_LOG_FILE}" SCHEDULES_PATH="${SCHEDULES}" \
      RECORDINGS_DIR="${RECORDINGS_DIR}" \
      /opt/scripts/log_monitor.sh
  fi
}

# -----------------------------
# Build CLI args for snappier
# -----------------------------
build_args () {
  ARGS=( -p "${PORT}" -h "${HOST}" )

  # EPG switches
  if [[ "${ENABLE_EPG,,}" == "1" || "${ENABLE_EPG,,}" == "true" ]]; then
    ARGS+=( -e )
    if [[ -n "${EPG_URLS_JSON}" ]]; then
      # The URLs carry the provider logins, and arguments are readable by every
      # user on the host. -m only seeds a config.json without sources (the CLI
      # ignores it otherwise), so pass it only then.
      if python3 -c 'import json,sys; sys.exit(not json.load(open(sys.argv[1])).get("epg_urls"))' "${CONFIG_FILE}" 2>/dev/null; then
        log "EPG sources: using the ones in config.json"
      else
        ARGS+=( -m "${EPG_URLS_JSON}" )
      fi
    elif [[ -n "${EPG_URL}" ]]; then
      ARGS+=( -u "${EPG_URL}" )
    fi
    ARGS+=( -i "${EPG_INTERVAL_HOURS}" )
  fi

  # Remux
  if [[ "${ENABLE_REMUX,,}" == "1" || "${ENABLE_REMUX,,}" == "true" ]]; then
    ARGS+=( -r )
  fi

  # Directories
  ARGS+=( --recordings "${RECORDINGS_DIR}" --movies "${MOVIES_DIR}" --series "${SERIES_DIR}" )
}

# The helper logs live as long as the container, which can be months
trim_logs () {
  local f
  while sleep 3600; do
    for f in "${LOG_ROOT}"/*.log; do
      if [[ -f "$f" && $(wc -c <"$f") -gt 20000000 ]]; then
        tail -c 5000000 "$f" >"$f.tmp" && cat "$f.tmp" >"$f"
        rm -f "$f.tmp"
      fi
    done
  done
}

# The CLI keeps reminders outside the mounted folders, so replacing the
# container (every update) lost them. Keep them beside schedules.json.
keep_reminders () {
  local file=/root/SnappierServer/reminders.json kept="${RECORDINGS_DIR}/reminders.json"
  if [[ -f "$file" && ! -L "$file" ]]; then
    mv "$file" "$kept" || return 0   # somebody mounts it already
  fi
  [[ -s "$kept" ]] || echo '{}' >"$kept"   # an empty file is logged as an error; a list would lose them
  ln -sfn "$kept" "$file"
}

# -----------------------------
# Boot sequence
# -----------------------------
# 1) Bring up notify first (so log monitor can post)
start_notify

# 2) Bring up the rest
start_helpers

trim_logs &
keep_reminders || log "WARN: reminders will not survive an update"

# 3) Locate binary
SNAPPIER_BIN="/opt/SnappierServer/snappier-server-cli"
if [[ ! -x "${SNAPPIER_BIN}" ]]; then
  # try versioned fallback
  SNAPPIER_BIN="/opt/SnappierServer/snappier-server-cli-v${SNAPPIER_SERVER_VERSION:-}-$(uname -m || echo linux-x64)"
fi
if [[ ! -x "${SNAPPIER_BIN}" ]]; then
  ALT_BIN="/opt/SnappierServer/snappier-server"
  if [[ -x "${ALT_BIN}" ]]; then
    SNAPPIER_BIN="${ALT_BIN}"
  fi
fi
if [[ ! -x "${SNAPPIER_BIN}" ]]; then
  ALT_MATCH="$(find /opt/SnappierServer -maxdepth 1 -type f -name 'snappier-server*' | head -n1)"
  if [[ -n "${ALT_MATCH}" && -x "${ALT_MATCH}" ]]; then
    SNAPPIER_BIN="${ALT_MATCH}"
  fi
fi
if [[ ! -x "${SNAPPIER_BIN}" ]]; then
  log "ERROR: Snappier Server CLI not found in /opt/SnappierServer"
  ls -la /opt/SnappierServer/ || true
  exit 1
fi

# 4) Build args & launch
build_args

# Increase Node.js heap size to 16GB for EPG processing to prevent OOM crashes
# when merging large EPG datasets from multiple sources (1M+ programmes)
# PKG_NODE_OPTIONS works with pkg-compiled binaries (pkg v5.8+)
# NODE_OPTIONS/UV_V8_OPTIONS are fallbacks for non-pkg Node.js binaries
export PKG_NODE_OPTIONS="--max-old-space-size=16384"
export NODE_OPTIONS="--max-old-space-size=16384"
export UV_V8_OPTIONS="--max-old-space-size=16384"

log "Launching: ${SNAPPIER_BIN} $(printf '%s ' "${ARGS[@]}" | sed -E 's/((username|password)=)[^&"[:space:]]*/\1***/g')"

# Guide downloads cut off by an earlier stop; the CLI never resumes or removes them
find /root/SnappierServer/epg -maxdepth 1 -type f -name 'epg.xml.*.part' -mmin +60 -delete 2>/dev/null || true
cd /opt/SnappierServer

# Filter noisy lines from container stdout to keep docker logs clean:
# - /serverStats health checks (every 30s from health_watcher)
# - Per-provider [Xtream] fetch lines (keep only the Total: summary)
# Full unfiltered output is always in $SNAP_LOG_FILE
FILTER_PIPE="/tmp/snappier_stdout"
mkfifo "$FILTER_PIPE" 2>/dev/null || true
grep --line-buffered -vE 'GET /serverStats |^\[Xtream\] (Fetching from:|Loaded .* categories|Mapped .* channel URLs)' < "$FILTER_PIPE" &
exec "${SNAPPIER_BIN}" "${ARGS[@]}" > "$FILTER_PIPE" 2>&1
