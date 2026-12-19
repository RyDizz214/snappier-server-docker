#!/usr/bin/env bash
set -euo pipefail

LOG_DIR="${LOG_DIR:-/logs}"
LOG_FILE="${LOG:-$LOG_DIR/snappier.log}"
NOTIFY_URL="${NOTIFY_URL:-http://127.0.0.1:9080/notify}"   # POST target
# Beside the CLI's log, which is kept when the container is replaced
STATE_FILE="${STATE_FILE:-${LOG_FILE%/*}/.log_monitor.pos}"
JOBS_FILE="${JOBS_FILE:-${STATE_FILE%.pos}.jobs}"
SELF_LOG="${SELF_LOG:-$LOG_DIR/log_monitor.log}"
RECORDINGS_DIR="${RECORDINGS_DIR:-/root/SnappierServer/Recordings}"
SERIES_DIR="${SERIES_DIR:-/root/SnappierServer/TVSeries}"

# Derive a proper health URL from NOTIFY_URL's host:port
# e.g., http://127.0.0.1:9080/notify  ->  http://127.0.0.1:9080/health
HEALTH_URL="${NOTIFY_HEALTH_URL:-$(printf '%s\n' "$NOTIFY_URL" | sed -E 's#(https?://[^/]+).*#\1/health#')}"

mkdir -p "$LOG_DIR"
log(){ printf '[logmon] %s %s\n' "$(date -u +%FT%TZ)" "$*" >> "$SELF_LOG"; }

echo "======================================================================" >> "$SELF_LOG"
echo "👁️  LOG MONITOR STARTING" >> "$SELF_LOG"
echo "======================================================================" >> "$SELF_LOG"
echo "📁 Monitoring: $LOG_FILE" >> "$SELF_LOG"
echo "📫 Notify URL: $NOTIFY_URL" >> "$SELF_LOG"

# ──────────────────────────────────────────────────────────────────────
# Webhook health probe (use /health on the same host:port)
# ──────────────────────────────────────────────────────────────────────
for i in {1..30}; do
  curl -fsS -m 1 "$HEALTH_URL" >/dev/null 2>&1 && { log "notify_webhook is reachable ($HEALTH_URL)"; break; }
  sleep 0.5
done

# ──────────────────────────────────────────────────────────────────────
# Wait for logfile to exist (or create empty)
# ──────────────────────────────────────────────────────────────────────
for i in {1..40}; do
  if [[ -f "$LOG_FILE" ]]; then
    break
  fi
  sleep 0.25
done
[[ -f "$LOG_FILE" ]] || { log "Log file not found: $LOG_FILE (creating empty)"; : >"$LOG_FILE"; }

# ──────────────────────────────────────────────────────────────────────
# Position in the log: "<inode> <start> <end> <doing|retry|done>" of the last
# line read. A line that was being handled when we stopped is handled again,
# but only once: one that stops the monitor twice is skipped.
# ──────────────────────────────────────────────────────────────────────
RESUME=""
RETRY_AT=""
if read -r p_inode p_start p_end p_state 2>/dev/null <"$STATE_FILE" && [[ "$p_inode$p_start$p_end" =~ ^[0-9]+$ ]]; then
  case "$p_state" in
    doing) RESUME="$p_inode:$p_start"; RETRY_AT="$p_inode:$p_start:$p_end" ;;
    retry) RESUME="$p_inode:$p_end"; log "WARN: skipping a line that stopped the monitor twice" ;;
    done)  RESUME="$p_inode:$p_end" ;;
  esac
fi

POS=""
mark(){  # one fixed-size write in place, so a kill cannot leave it empty
  printf '%-70s\n' "${POS//:/ } $1" 1<>"$STATE_FILE" || true
}

# What is known about the jobs, for the lines that follow a restart
SAVED_JOBS=""
save_jobs(){
  local now
  now="$(declare -p "${!JOB_@}" "${!PENDING_@}" REMUX_EXIT_CODE FILE_DONE 2>/dev/null)" || true
  [[ "$now" == "$SAVED_JOBS" ]] && return 0
  (umask 077; printf '%s\n' "$now" >"$JOBS_FILE.tmp") && mv -f "$JOBS_FILE.tmp" "$JOBS_FILE" && SAVED_JOBS="$now" || true
}

# The CLI logs a reconnect only when it took more than one try. The next part
# holding video is the proof for the others.
check_gaps(){
  local job part
  for job in "${!JOB_GAP_FILE[@]}"; do
    part="$RECORDINGS_DIR/${JOB_GAP_FILE[$job]}"
    if [[ -n "${JOB_GAP[$job]:-}" && ! -s "$part" && ! -s "${part%.ts}.mkv" ]]; then continue; fi
    if [[ "${JOB_GAP[$job]:-}" == "told" ]]; then
      local -a gap_args=(job_id "$(shorten_job "$job")" job_id_full "$job" program "${JOB_PROGRAM[$job]:-}"
                         detail "Recording again$([[ "$part" =~ \.part([0-9]+)\. ]] && echo "; the rest is saved as part ${BASH_REMATCH[1]}").")
      [[ -n "${JOB_CHANNEL[$job]:-}" ]] && gap_args+=(channel "${JOB_CHANNEL[$job]}")
      post_action recording_resumed "${gap_args[@]}"
    fi
    unset 'JOB_GAP[$job]' 'JOB_GAP_FILE[$job]'
  done
}

line_done(){
  check_gaps
  save_jobs
  mark done
}

# ──────────────────────────────────────────────────────────────────────
# JSON helpers (Python is available in the image)
# ──────────────────────────────────────────────────────────────────────
post_kv(){  # build {"k":"v",...} safely
  python3 - "$@" <<'PY'
import json,sys
args=sys.argv[1:]
d={}
it=iter(args)
for k,v in zip(it,it):
    d[k]=v.replace("\x1f","\n")  # see lookup_schedule
print(json.dumps(d, ensure_ascii=False))
PY
}

post_action() {
  # $1 = action, remaining as k v k v ...
  action="$1"; shift || true
  body="$(post_kv action "$action" "$@")"
  log "POST → $NOTIFY_URL : $body"

  # Retry configuration
  local max_attempts=2
  local retry_delay="${NOTIFY_RETRY_DELAY:-2}"
  # Any action can be the first one after an EPG refresh, when the webhook
  # reloads its caches (~15s). A shorter limit gives up while the webhook is
  # still working, and the retry then sends the same message from its other
  # worker. Pushover outages are retried by the webhook itself, not here.
  local timeout=45
  local attempt=1

  while [[ $attempt -le $max_attempts ]]; do
    # Use -f to fail on HTTP errors, capture output and exit code
    set +e  # Temporarily disable exit-on-error
    response=$(curl -fsS -m "$timeout" \
      -H 'Content-Type: application/json' \
      -X POST \
      --data "$body" \
      "$NOTIFY_URL" 2>&1)
    curl_exit=$?
    set -e

    if [[ $curl_exit -eq 0 ]]; then
      # Success
      echo "$response" | sed 's/^/[notify] /' >> "$SELF_LOG"
      log "POST succeeded (attempt $attempt/$max_attempts)"
      return 0
    else
      # Failed
      log "ERROR: POST failed (attempt $attempt/$max_attempts) with exit code $curl_exit"
      log "Response: $response"

      if [[ $attempt -lt $max_attempts ]]; then
        log "Retrying in ${retry_delay}s..."
        sleep "$retry_delay"
        # Exponential backoff
        retry_delay=$((retry_delay * 2))
        attempt=$((attempt + 1))
      else
        log "ERROR: All $max_attempts attempts failed, giving up"
        return 0  # non-fatal — don't crash log_monitor
      fi
    fi
  done
}

trim(){ sed 's/^[[:space:]]*//;s/[[:space:]]*$//' ; }

# Append stream metadata (airtime, provider_domain, stream_id) to an args array
# Fill JOB_AIRTIME / JOB_PROVIDER / JOB_STREAM_ID for a job from the ffmpeg
# wrapper log. For catch-ups the timeshift URL has airtime + provider +
# stream_id; for live recordings the live URL has provider + stream_id.
# The stream_id resolves to an exact EPG channel via the Xtream API cache.
# Usage: load_stream_meta job_id_full
load_stream_meta() {
  local job="$1" wrapper_log line provider sid air
  [[ -z "$job" ]] && return 0
  wrapper_log="${FFMPEG_WRAPPER_LOG:-/root/SnappierServer/logs/ffmpeg_wrapper.log}"
  [[ -f "$wrapper_log" ]] || return 0
  # Search from end of file — the job UUID will be in recent lines. Only lines
  # carrying the stream URL: later lines for the job (remux etc.) have none.
  line="$(tac "$wrapper_log" 2>/dev/null | grep -F "$job" | grep -m1 -E '/(timeshift|live)/' || true)"
  [[ -z "$line" ]] && return 0
  provider="$(echo "$line" | grep -oP 'https?://\K[^/]+(?=/(timeshift|live)/)' | sed 's/:[0-9]*$//' || true)"
  air="$(echo "$line" | grep -oP '/timeshift/[^/]+/[^/]+/\d+/\K\d{4}-\d{2}-\d{2}:\d{2}-\d{2}' || true)"
  # Last numeric segment before .ts:
  #   Timeshift: /timeshift/user/pass/dur/airtime/STREAM_ID.ts
  #   Live:      /live/user/pass/STREAM_ID.ts
  sid="$(echo "$line" | grep -oP '/(?:timeshift|live)/.*?/(\d+)\.ts' | grep -oP '/(\d+)\.ts$' | grep -oP '\d+' || true)"
  if [[ -n "$air" ]]; then
    JOB_AIRTIME["$job"]="$air"
    log "Extracted timeshift info: airtime=$air provider=$provider stream_id=$sid (job: $job)"
  elif [[ -n "$provider" || -n "$sid" ]]; then
    log "Extracted stream info: provider=$provider stream_id=$sid (job: $job)"
  fi
  [[ -n "$provider" ]] && JOB_PROVIDER["$job"]="$provider"
  [[ -n "$sid" ]] && JOB_STREAM_ID["$job"]="$sid"
  return 0
}

# Usage: append_stream_meta args_name job_id
append_stream_meta() {
  local -n _arr="$1"
  local _job="$2"
  [[ -z "$_job" ]] && return 0
  # Start-time capture can miss (event read before ffmpeg logged its URL, or a
  # container restart mid-recording). Without stream meta the webhook can only
  # guess the channel by title, so re-read the wrapper log now.
  if [[ -z "${JOB_STREAM_ID[$_job]:-}" ]]; then
    load_stream_meta "$_job"
  fi
  if [[ -n "${JOB_AIRTIME[$_job]:-}" ]]; then
    _arr+=(airtime "${JOB_AIRTIME[$_job]}")
  fi
  if [[ -n "${JOB_PROVIDER[$_job]:-}" ]]; then
    _arr+=(provider_domain "${JOB_PROVIDER[$_job]}")
  fi
  if [[ -n "${JOB_STREAM_ID[$_job]:-}" ]]; then
    _arr+=(stream_id "${JOB_STREAM_ID[$_job]}")
  fi
}

# ──────────────────────────────────────────────────────────────────────
# Metadata derivation from TS filenames
# Patterns seen:
#   Recording:  Channel--Program--START--END--UUID.ts
#   Catch-up :  --Program--START--UUID.ts           (no channel segment)
# ──────────────────────────────────────────────────────────────────────
basename_noext(){
  local p="$1"
  p="${p##*/}"           # strip path
  p="${p%.ts}"           # strip extension
  printf '%s' "$p"
}

normalize_text(){
  # Replace sequences of underscores with spaces, collapse spaces, trim
  printf '%s' "$1" | sed -E 's/_+/ /g; s/[[:space:]]+/ /g; s/^[[:space:]]+|[[:space:]]+$//g'
}

clean_channel(){
  python3 - "$1" <<'PY'
import re, sys

REGION_PREFIXES = {"US", "CA", "UK", "AU", "MX", "NZ"}

val = sys.argv[1]
if '|' in val:
    val = val.split('|', 1)[1]
val = val.strip()
val = val.replace('_', ' ')
val = re.sub(r'\.us\b', '', val, flags=re.IGNORECASE)
parts = val.split()
if len(parts) > 1 and parts[0].isalpha() and parts[0].isupper() and parts[0].upper() in REGION_PREFIXES:
    val = ' '.join(parts[1:])
val = re.sub(r'\s+', ' ', val)
print(val.strip())
PY
}

shorten_job(){
  local id="$1"
  [[ -z "$id" ]] && return
  if [[ "$id" =~ ^([a-f0-9]{8})- ]]; then
    printf '%s' "${BASH_REMATCH[1]}"
  elif (( ${#id} > 12 )); then
    printf '%s…' "${id:0:12}"
  else
    printf '%s' "$id"
  fi
}

final_media_path(){
  local ts_path="$1"
  local code="${2:-0}"
  local result="$ts_path"
  if [[ "$code" != "0" ]]; then
    printf '%s' "$result"
    return
  fi
  case "$ts_path" in
    *.ts|*.TS)
      local base="${ts_path%.[tT][sS]}"
      local cand=""
      for ext in mkv MKV mp4 MP4 m4v M4V; do
        cand="${base}.${ext}"
        if [[ -f "$cand" ]]; then
          printf '%s' "$cand"
          return
        fi
      done
      result="${base}.mkv"
      ;;
  esac
  printf '%s' "$result"
}

resolve_timestamp(){
  python3 - "$1" "${2:-}" <<'PY'
import sys
sys.path.insert(0, '/opt/scripts')
from timestamp_helpers import resolve

primary = (sys.argv[1] if len(sys.argv) > 1 else "").strip()
fallback = (sys.argv[2] if len(sys.argv) > 2 else "").strip()
dt = resolve(primary, fallback)

if dt is not None:
    print(dt.isoformat())
elif primary:
    print(primary)
elif fallback:
    print(fallback)
else:
    print("")
PY
}

format_schedule_time(){
  python3 - "$1" "${2:-}" <<'PY'
import os, sys
sys.path.insert(0, '/opt/scripts')
from timestamp_helpers import resolve
try:
    from zoneinfo import ZoneInfo
except ImportError:
    ZoneInfo = None

primary = (sys.argv[1] if len(sys.argv) > 1 else "").strip()
fallback = (sys.argv[2] if len(sys.argv) > 2 else "").strip()
dt = resolve(primary, fallback)

if dt is None:
    print("")
    raise SystemExit

tz_name = os.environ.get("TZ")
if tz_name and ZoneInfo is not None:
    try:
        dt = dt.astimezone(ZoneInfo(tz_name))
    except Exception:
        dt = dt.astimezone()
else:
    dt = dt.astimezone()

print(dt.strftime("%Y-%m-%d %I:%M %p %Z"))
PY
}

parse_ts_meta(){
  # echo 'key=value' lines for: kind, channel, program, start, end, uuid
  python3 - "$1" <<'PY'
import re, sys
from pathlib import Path

path = sys.argv[1]
name = Path(path).name
lower = name.lower()
for ext in ('.ts', '.mkv', '.mp4', '.m4v'):
    if lower.endswith(ext):
        name = name[: -len(ext)]
        lower = name.lower()
        break
parts = name.split('--')

def norm(s: str) -> str:
    s = (s or '').replace('_', ' ').strip()
    return re.sub(r'\s+', ' ', s)

kind = 'recording'
channel = ''
program = ''
start = ''
end = ''
uuid = ''

if parts and parts[0] == '':
    meaningful = [p for p in parts[1:] if p]
    kind = 'catchup'
    channel = ''
    program = norm(meaningful[0]) if len(meaningful) > 0 else ''
    start = meaningful[1] if len(meaningful) > 1 else ''
    uuid = meaningful[2] if len(meaningful) > 2 else ''
    end = ''
elif len(parts) == 2 and re.fullmatch(r'[A-Za-z0-9-]{8,}', parts[1] or ''):
    kind = 'movie'
    channel = ''
    program = norm(parts[0]) if parts else ''
    start = ''
    end = ''
    uuid = parts[1]
else:
    kind = 'recording'
    # Extract UUID using regex pattern (handles any number of -- separators in program title)
    uuid_match = re.search(r'([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})', name, re.IGNORECASE)
    if uuid_match:
        uuid = uuid_match.group(1)
        # Remove UUID from name to parse other fields correctly
        name_without_uuid = name.split('--' + uuid)[0]
        recording_parts = name_without_uuid.split('--')
        channel = norm(recording_parts[0]) if recording_parts else ''
        program = norm(recording_parts[1]) if len(recording_parts) > 1 else ''
        # After removing UUID, the last two remaining parts are start and end
        remaining = [p for p in recording_parts[2:] if p]
        if len(remaining) >= 2:
            # Both start and end timestamps present
            start = remaining[-2]
            end = remaining[-1]
        elif len(remaining) == 1:
            # Only one timestamp present - it's the START time (recordings in progress)
            start = remaining[0]
            end = ''
        else:
            # No timestamps
            start = ''
            end = ''
    else:
        # Fallback to positional parsing if no UUID found
        channel = norm(parts[0]) if parts else ''
        program = norm(parts[1]) if len(parts) > 1 else ''
        start = parts[2] if len(parts) > 2 else ''
        end = parts[3] if len(parts) > 3 else ''
        uuid = parts[4] if len(parts) > 4 else ''

for key, value in (
    ('kind', kind),
    ('channel', channel),
    ('program', program),
    ('start', start),
    ('end', end),
    ('uuid', uuid),
):
    print(f'{key}={value}')
PY
}

lookup_schedule(){
  local job="$1"
  local file_hint="${2:-}"
  python3 - "$job" "$file_hint" <<'PY'
import json, sys, os, glob, re
job = sys.argv[1]
file_hint = sys.argv[2] if len(sys.argv) > 2 else ""
program = channel = when = when_end = desc = year = movie_type = ""
paths = []
env_primary = os.environ.get("SCHEDULES_PATH")
env_secondary = os.environ.get("SCHEDULES")
for candidate in (env_primary, env_secondary,
                  "/root/SnappierServer/Recordings/schedules.json",
                  "/root/SnappierServer/schedules.json"):
    if not candidate:
        continue
    if candidate in paths:
        continue
    paths.append(candidate)

# First check schedules.json files
for path in paths:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh) or {}
        info = data.get(job) or {}
        if info:
            program = info.get("programme_name", "") or info.get("program", "")
            channel = info.get("channel_name", "") or info.get("channel", "")
            # Don't use playlistName as channel - let EPG enrichment find the real channel
            when = info.get("start_time", "")
            when_end = info.get("end_time", "")
            desc = info.get("description", "") or info.get("desc", "")
            year = info.get("year", "") or info.get("releaseYear", "")
            movie_type = info.get("type", "")
            break
    except Exception:
        continue

# If not found in schedules, try metadata files (for movies)
if not program and file_hint:
    # Try to find metadata file matching the job ID
    metadata_dirs = [
        "/root/SnappierServer/Movies/metaData",
        "/root/SnappierServer/Movies/metadata",
        "/root/SnappierServer/Recordings/metaData",
        "/root/SnappierServer/Recordings/metadata",
        "/root/SnappierServer/TVSeries/metaData",
        "/root/SnappierServer/TVSeries/metadata",
    ]
    for meta_dir in metadata_dirs:
        try:
            # Look for metadata file with matching job ID
            pattern = f"{meta_dir}/*{job}*.meta.json"
            matches = glob.glob(pattern)
            if matches:
                with open(matches[0], "r", encoding="utf-8") as fh:
                    meta = json.load(fh) or {}
                program = meta.get("programme_name", "") or meta.get("program", "")
                channel = meta.get("channel_name", "") or meta.get("channel", "")
                # Don't use playlistName as channel - let EPG enrichment find the real channel
                when = meta.get("start_time", "")
                when_end = meta.get("end_time", "")
                desc = meta.get("description", "") or meta.get("desc", "")
                year = meta.get("year", "") or meta.get("releaseYear", "")
                movie_type = meta.get("type", "")
                break
        except Exception:
            continue

for key, value in (("program", program), ("channel", channel), ("start_time", when), ("end_time", when_end), ("description", desc), ("year", year), ("type", movie_type)):
    # The shell reads this line by line. Newlines travel as \x1f and are
    # restored in post_kv, or descriptions would be cut to their first line.
    value = re.sub(r"\r?\n|\r", "\x1f", str(value or ""))
    print(f"{key}={value}")
PY
}

recover_job_meta(){
  local job="$1"
  python3 - "$job" "$LOG_FILE" <<'PY'
import sys, re
job = sys.argv[1]
path = sys.argv[2]
program = ""
channel = ""

def norm(text):
    return re.sub(r"\s+", " ", text.replace("_", " ").strip())

try:
    with open(path, 'r', encoding='utf-8', errors='ignore') as fh:
        lines = fh.readlines()
    for line in reversed(lines[-5000:]):
        if job not in line:
            continue
        if 'Download started:' in line or '.ts' in line:
            m = re.search(r'(/[^\s]+\.ts)', line)
            if m:
                core = m.group(1).split('/')[-1]
                if core.lower().endswith('.ts'):
                    core = core[:-3]
                parts = core.split('--')
                if parts and parts[0] == '':
                    if len(parts) > 1:
                        program = norm(parts[1]) or program
                else:
                    if parts:
                        channel = norm(parts[0]) or channel
                    if len(parts) > 1:
                        program = norm(parts[1]) or program
                if program or channel:
                    break
        if 'immediate branch' in line:
            m = re.search(r'for (.+) on (.+)$', line.strip())
            if m:
                program = norm(m.group(1)) or program
                channel = norm(m.group(2)) or channel
                break
        if 'recorded process for job-id' in line and '--' in line:
            parts = line.split('--')
            if parts:
                channel = norm(parts[0].split(':')[-1]) or channel
            if len(parts) > 1:
                program = norm(parts[1]) or program
            if program or channel:
                break
except Exception:
    pass

print(f"program={program}")
print(f"channel={channel}")
PY
}

resolve_job_meta(){
  local job="$1"
  local program="${JOB_PROGRAM[$job]:-}"
  local channel="${JOB_CHANNEL[$job]:-}"

  if [[ -z "$program" || -z "$channel" ]]; then
    declare -A S=()
    while IFS='=' read -r k v; do
      if [[ -n "$k" ]]; then
        S["$k"]="$v"
      fi
    done < <(lookup_schedule "$job")
    [[ -z "$program" ]] && program="${S[program]:-$program}"
    [[ -z "$channel" ]] && channel="${S[channel]:-$channel}"
  fi

  if [[ -z "$program" || -z "$channel" ]]; then
    declare -A BACK=()
    while IFS='=' read -r k v; do
      if [[ -n "$k" ]]; then
        BACK["$k"]="$v"
      fi
    done < <(recover_job_meta "$job")
    [[ -z "$program" ]] && program="${BACK[program]:-$program}"
    [[ -z "$channel" ]] && channel="${BACK[channel]:-$channel}"
  fi

  printf 'program=%s\n' "$program"
  printf 'channel=%s\n' "$channel"
}

find_live_job(){
  local prog="$1" channel="$2"
  python3 - "$prog" "$channel" <<'PY'
import json, os, sys, time, re
from datetime import datetime, timezone, timedelta

REGION_PREFIXES = {"US", "CA", "UK", "AU", "MX", "NZ"}

def norm(text):
    if not text:
        return ""
    text = text.replace('_', ' ').strip()
    text = re.sub(r"\.(us|ca|uk|au|mx|nz)\b", "", text, flags=re.IGNORECASE)
    parts = text.split()
    if len(parts) > 1 and parts[0].isalpha() and parts[0].isupper() and parts[0].upper() in REGION_PREFIXES:
        text = ' '.join(parts[1:])
    text = re.sub(r"\s+", " ", text)
    return text.lower()

target_prog = norm(sys.argv[1])
target_chan = norm(sys.argv[2])

env_primary = os.environ.get("SCHEDULES_PATH")
env_secondary = os.environ.get("SCHEDULES")
candidate_paths = []
for candidate in (env_primary, env_secondary,
                  "/root/SnappierServer/Recordings/schedules.json",
                  "/root/SnappierServer/schedules.json"):
    if not candidate:
        continue
    if candidate in candidate_paths:
        continue
    candidate_paths.append(candidate)

data = {}
for candidate in candidate_paths:
    try:
        with open(candidate, "r", encoding="utf-8") as fh:
            payload = json.load(fh) or {}
        if payload:
            data = payload
            break
    except Exception:
        continue

best = None
best_diff = None
best_score = None
now = time.time()

def parse_start(raw):
    if not raw:
        return None
    raw_str = str(raw).strip()
    if not raw_str:
        return None
    try:
        iso_candidate = raw_str.replace(" ", "T", 1) if " " in raw_str and "T" not in raw_str else raw_str
        iso_candidate = iso_candidate.replace("Z", "+00:00")
        return datetime.fromisoformat(iso_candidate).timestamp()
    except Exception:
        pass
    digits = "".join(ch for ch in raw_str if ch.isdigit())
    if len(digits) < 12:
        return None
    digits = (digits + "0" * 14)[:14]
    try:
        base = datetime.strptime(digits, "%Y%m%d%H%M%S")
    except Exception:
        return None
    offset_match = re.search(r'([+-]\d{2}:?\d{2})', raw_str)
    tzinfo = timezone.utc
    if offset_match:
        off = offset_match.group(1).replace(":", "")
        sign = 1 if off[0] == "+" else -1
        hours = int(off[1:3])
        minutes = int(off[3:5])
        delta = timedelta(hours=hours, minutes=minutes)
        if sign < 0:
            delta = -delta
        tzinfo = timezone(delta)
    aware = base.replace(tzinfo=tzinfo)
    return aware.timestamp()

def collect(entry, *keys):
    values = []
    seen = set()
    for key in keys:
        val = entry.get(key)
        if not isinstance(val, str):
            continue
        normed = norm(val)
        if not normed or normed in seen:
            continue
        seen.add(normed)
        values.append(normed)
    return values

def score_match(target, candidates, exact_weight=100, prefix_weight=70, partial_weight=55, token_weight=8):
    if not target or not candidates:
        return 0
    target_tokens = [tok for tok in target.split() if tok]
    best_local = 0
    for cand in candidates:
        if not cand:
            continue
        if cand == target:
            best_local = max(best_local, exact_weight)
            continue
        if cand.startswith(target) or target.startswith(cand):
            best_local = max(best_local, prefix_weight)
            continue
        if target in cand or cand in target:
            best_local = max(best_local, partial_weight)
            continue
        cand_tokens = [tok for tok in cand.split() if tok]
        overlap = len(set(target_tokens) & set(cand_tokens))
        if overlap:
            best_local = max(best_local, token_weight * overlap)
    return best_local

for job_id, entry in data.items():
    prog_candidates = collect(entry, "programme_name", "program", "programme_title", "title")
    chan_candidates = collect(entry, "channel_name", "channel", "device_name", "channel_display")

    chan_score = score_match(target_chan, chan_candidates, exact_weight=120, prefix_weight=90, partial_weight=70, token_weight=12)
    prog_score = score_match(target_prog, prog_candidates)
    combined_score = chan_score * 10 + prog_score  # weight channel higher to avoid cross-channel collisions

    if combined_score == 0:
        continue

    start_raw = entry.get("start_time") or ""
    start_ts = parse_start(start_raw)
    diff = abs(now - start_ts) if start_ts is not None else None

    better_score = best_score is None or combined_score > best_score
    same_score_better_time = (combined_score == (best_score or 0)) and diff is not None and (best_diff is None or diff < best_diff)

    if better_score or same_score_better_time:
        best = (job_id, start_raw)
        best_score = combined_score
        best_diff = diff

if best:
    job_id, start_raw = best
    print(f"job_id={job_id}")
    print(f"start={start_raw}")
PY
}

# Keep minimal state to join events
declare -A JOB_KIND=()        # job_id -> catchup|recording (best effort)
declare -A JOB_PROGRAM=()     # job_id -> program
declare -A JOB_CHANNEL=()     # job_id -> channel
declare -A JOB_FILE=()        # job_id -> file path
declare -A JOB_STATUS=()      # job_id -> last known lifecycle state
declare -A JOB_SCHEDULED_AT=()  # job_id -> formatted scheduled_at string
declare -A JOB_START_RAW=()     # job_id -> original start timestamp
declare -A JOB_START_LOCAL=()   # job_id -> formatted local start
declare -A JOB_END_RAW=()       # job_id -> original end timestamp
declare -A JOB_END_LOCAL=()     # job_id -> formatted local end
declare -A JOB_DESC=()          # job_id -> description/overview (if known)
declare -A JOB_YEAR=()          # job_id -> release year for movies
declare -A JOB_TYPE=()          # job_id -> content type/genre for movies
declare -A JOB_AIRTIME=()       # job_id -> air time from timeshift URL (YYYY-MM-DD:HH-MM)
declare -A JOB_PROVIDER=()      # job_id -> provider domain from timeshift URL
declare -A JOB_STREAM_ID=()     # job_id -> stream ID from timeshift URL
declare -A REMUX_EXIT_CODE=()   # ts basename -> exit code from [remux] ffmpeg exited event
declare -A FILE_DONE=()         # ts basename -> completion/failure already sent for that file
declare -A JOB_GAP=()           # job_id -> "told" or "quiet" while it is not receiving video
declare -A JOB_REC_FROM=()      # job_id -> when its recording started (epoch; "window": a catch-up)
declare -A JOB_GAP_FILE=()      # job_id -> file the recording carries on into
declare -A JOB_GAP_COUNT=()     # job_id -> interruptions reported so far
declare -A JOB_USER_CANCEL=()   # job_id -> 1 once the user cancelled it
declare -A JOB_LAST_ERROR=()    # job_id -> last reason the source gave for not sending video
MAX_GAP_NOTICES=3               # per job, so a flapping stream cannot flood the phone

PENDING_LIVE_PROGRAM=""
PENDING_LIVE_CHANNEL=""
PENDING_LIVE_TS=0
declare -A JOB_LIVE_SENT=()  # job_id -> already notified for live start

remember_job(){
  local job="$1" kind="$2" program="$3" channel="$4"
  if [[ -n "${kind}" ]]; then
    JOB_KIND["$job"]="$kind"
  fi
  if [[ -n "${program}" && "${program,,}" != "unknown" ]]; then
    JOB_PROGRAM["$job"]="$program"
  fi
  if [[ -n "${channel}" && "${channel,,}" != "unknown" ]]; then
    JOB_CHANNEL["$job"]="$(clean_channel "$channel")"
  fi
}

delete_schedule_entry(){
  local job="$1"
  [[ -n "$job" ]] || return

  # Use Snappier's DELETE API instead of direct file manipulation
  # This properly invalidates the in-memory schedule cache
  local api_base="${SNAPPY_API_BASE:-https://127.0.0.1:8000}"
  local api_token="${SNAPPIER_API_TOKEN:-}"
  local url="${api_base}/schedules/${job}"

  log "Attempting to delete schedule via API: $url"

  # Call the DELETE endpoint and capture HTTP status code separately
  # Use -w to get status code without -f flag (which crashes on 4xx/5xx)
  local http_code response curl_exit=0
  local -a curl_opts=(-sS -k --connect-timeout 5 -m 15 -X DELETE -w "\n%{http_code}")
  [[ -n "$api_token" ]] && curl_opts+=(-H "x-api-token: $api_token")
  # "|| curl_exit" matters: under set -e a failed curl would end log_monitor,
  # and with it every later notification.
  response=$(curl "${curl_opts[@]}" "$url" 2>&1) || curl_exit=$?

  # Extract status code from last line
  http_code=$(echo "$response" | tail -n1)
  response=$(echo "$response" | head -n-1)

  # Handle curl errors (connection failures, etc)
  if [[ $curl_exit -ne 0 ]]; then
    log "[schedule_cleanup] ERROR: Curl request failed for job $job (exit code: $curl_exit)"
    [[ -n "$response" ]] && log "[schedule_cleanup] Response: $response"
    return 0  # non-fatal — don't crash log_monitor
  fi

  # Treat 200 (deleted) and 404 (not found) as success
  # 404 means the schedule doesn't exist - cleanup goal achieved either way
  if [[ "$http_code" == "200" ]] || [[ "$http_code" == "404" ]]; then
    log "[schedule_cleanup] Successfully deleted job $job via API (HTTP $http_code)"
    echo "removed"
    return 0
  else
    # Actual error (5xx, timeout, etc)
    log "[schedule_cleanup] WARN: Failed to delete job $job via API (HTTP $http_code)"
    [[ -n "$response" ]] && log "[schedule_cleanup] Response: $response"
    return 0  # non-fatal — don't crash log_monitor
  fi
}

note_start(){  # by the CLI's time stamp: after a restart we may read it late
  local stamp=""
  [[ -z "${JOB_REC_FROM[$1]:-}" ]] || return 0
  [[ "$line" =~ ^\[([0-9-]+T[0-9:.]+Z)\] ]] && stamp="$(date -d "${BASH_REMATCH[1]}" +%s 2>/dev/null || true)"
  JOB_REC_FROM["$1"]="${stamp:-$EPOCHSECONDS}"
}

set_job_status(){
  local job="$1" status="$2"
  if [[ -z "$job" || -z "$status" ]]; then
    return
  fi
  JOB_STATUS["$job"]="$status"
  case "$status" in recording_started|recording_live_started) note_start "$job" ;; esac
}

get_job_status(){
  local job="$1"
  if [[ -z "$job" ]]; then
    return
  fi
  printf '%s' "${JOB_STATUS[$job]:-}"
}

# ──────────────────────────────────────────────────────────────────────
# Main loop
# ──────────────────────────────────────────────────────────────────────
# Only a file of our own and of a sane size; it is executed.
if [[ -f "$JOBS_FILE" && -O "$JOBS_FILE" && $(wc -c <"$JOBS_FILE") -lt 1000000 ]]; then
  # shellcheck disable=SC1090
  source "$JOBS_FILE" || log "WARN: could not read $JOBS_FILE"
fi
log "reading $LOG_FILE from ${RESUME:-the end}"

while IFS= read -r line; do
  POS="${line%%$'\t'*}"
  line="${line#*$'\t'}"
  if [[ "$POS" == "$RETRY_AT" ]]; then mark retry; else mark doing; fi

  if [[ -z "$line" ]]; then
    line_done
    continue
  fi

  line_lower="${line,,}"

  # 1) SaveCatchup start (only record job id now; send START when we get the path from FFmpeg)
  if [[ "$line" =~ \[/SaveCatchup\]\ starting\ catchup\ download\ \(job-id:\ ([A-Fa-f0-9-]+)\) ]]; then
    job="${BASH_REMATCH[1]}"
    JOB_REC_FROM["$job"]=window  # a catch-up is fetched from the start of its programme
    remember_job "$job" "catchup" "" ""
    # Don't set status here - let FFmpeg download started handler send the notification
    log "catchup job seen (start marker): $job"
    line_done; continue
  fi

  # 2) SaveCatchup finished
  if [[ "$line" =~ \[/SaveCatchup\]\ catchup\ download\ finished\ \(job-id:\ ([A-Fa-f0-9-]+)\)\ with\ code=([0-9-]+) ]]; then
    job="${BASH_REMATCH[1]}"; code="${BASH_REMATCH[2]}"
    kind="${JOB_KIND[$job]:-catchup}"

    # If remux is enabled AND download succeeded, wait for remux completion to send notification
    # If download failed (non-zero exit), send catchup_failed immediately — no remux will occur
    if [[ "${ENABLE_REMUX:-0}" == "1" || "${ENABLE_REMUX:-0}" == "true" ]] && [[ "$code" == "0" ]]; then
      log "Catch-up download finished (job: $job), waiting for remux completion to send notification"
      line_done; continue
    fi

    # If remux is disabled, send completion notification now
    program="${JOB_PROGRAM[$job]:-}"
    channel="${JOB_CHANNEL[$job]:-}"
    file="${JOB_FILE[$job]:-}"
    start_raw="${JOB_START_RAW[$job]:-}"
    start_local="${JOB_START_LOCAL[$job]:-}"

    # Default to "catchup_completed" (maps to ACTION_MAP)
    action="catchup_completed"
    if [[ "$code" != "0" && "$code" != "" ]]; then
      action="catchup_failed"
    fi

    if [[ -n "$job" ]]; then
      declare -a payload_args=(job_id "$(shorten_job "$job")" job_id_full "$job" exit_code "$code")
      if [[ -n "$program" ]]; then
        payload_args+=(program "$program")
      fi
      if [[ -n "$channel" ]]; then
        payload_args+=(channel "$channel")
      fi
      if [[ -n "$file" ]]; then
        payload_args+=(file "$file")
      fi
      if [[ -n "$start_raw" ]]; then
        payload_args+=(start "$start_raw")
      fi
      if [[ -n "$start_local" ]]; then
        payload_args+=(start_local "$start_local")
      fi
      append_stream_meta payload_args "$job"
      post_action "$action" "${payload_args[@]}"
      set_job_status "$job" "$action"
    else
      post_action "$action" exit_code "$code" program "$program" channel "$channel"
    fi
    line_done; continue
  fi

  # 3) FFmpeg download started -> has full path (good place to send catchup_started/recording_started)
  if [[ "$line" =~ \[saveWithFfmpeg\]\ Download\ started:\ ([^[:space:]]+\.(ts|TS|mkv|MKV|mp4|MP4|m4v|M4V)) ]]; then
    file="${BASH_REMATCH[1]}"
    # Parse filename into fields
    declare -A M=()
    while IFS='=' read -r k v; do M["$k"]="$v"; done < <(parse_ts_meta "$file")

    # Determine job/uuid and supplement metadata from schedules when possible
    uuid="${M[uuid]:-}"
    if [[ -z "$uuid" && "$file" =~ --([A-Za-z0-9-]{8,}) ]]; then
      uuid="${BASH_REMATCH[1]}"
      M[uuid]="$uuid"
    fi

    declare -A S=()
    if [[ -n "$uuid" ]]; then
      while IFS='=' read -r k v; do
        [[ -z "$k" ]] && continue
        S["$k"]="$v"
      done < <(lookup_schedule "$uuid" "$file")
    fi

    # Check if we already know the job type (e.g. [/SaveCatchup] seen before filename)
    # The stored kind takes priority over filename-based detection, since newer server
    # versions include channel prefixes in catch-up filenames which confuses parse_ts_meta
    if [[ -n "$uuid" && -n "${JOB_KIND[$uuid]:-}" ]]; then
      kind="${JOB_KIND[$uuid]}"
    else
      kind="${M[kind]:-recording}"
    fi
    if [[ "$file" == */Movies/* ]]; then
      kind="movie"
    elif [[ "$file" == */TVSeries/* ]]; then
      kind="series"
    fi
    program="${M[program]:-}"
    channel="${M[channel]:-}"

    # For movies and series, ALWAYS prefer schedule name over filename
    # (filenames can't have colons, proper punctuation, etc.)
    if [[ "$kind" == "movie" || "$kind" == "series" ]]; then
      if [[ -n "${S[program]:-}" ]]; then
        program="${S[program]}"
      fi
    elif [[ -z "$program" || "${program,,}" == "unknown" ]]; then
      program="${S[program]:-$program}"
    fi
    if [[ -z "$channel" || "${channel,,}" == "unknown" ]]; then
      channel="${S[channel]:-$channel}"
    fi
    if [[ "$kind" == "movie" ]]; then
      channel=""
    fi
    if [[ -z "$program" ]]; then
      program="Unknown"
    fi
    if [[ -z "$channel" ]]; then
      case "$kind" in
        movie|catchup) channel="" ;;
        *) channel="Unknown" ;;
      esac
    fi
    if [[ -n "$channel" ]]; then
      channel="$(clean_channel "$channel")"
    fi

    # Resolve start time:
    # - Catch-ups: prefer filename download timestamp (M[start]) because providers often send
    #   unreliable bare time strings (e.g. "4:00 PM" with no date/timezone). The download
    #   timestamp is always close to the actual air time and has a full date+timezone.
    # - Recordings: prefer filename timestamp (M[start]) as primary, schedule as fallback.
    if [[ "$kind" == "catchup" ]]; then
      start_raw="$(resolve_timestamp "${M[start]:-}" "${S[start_time]:-}")"
    else
      start_raw="$(resolve_timestamp "${M[start]:-}" "${S[start_time]:-}")"
    fi
    log "DEBUG: M[start]='${M[start]:-}' S[start_time]='${S[start_time]:-}' start_raw='$start_raw'"

    # Resolve end time (prefer schedule data over filename, as schedule is more reliable)
    end_raw="$(resolve_timestamp "${S[end_time]:-}" "${M[end]:-}")"
    log "DEBUG: M[end]='${M[end]:-}' S[end_time]='${S[end_time]:-}' end_raw='$end_raw'"

    if [[ -n "$uuid" ]]; then
      remember_job "$uuid" "$kind" "$program" "$channel"
      JOB_FILE["$uuid"]="$file"
      if [[ -n "$start_raw" ]]; then
        JOB_START_RAW["$uuid"]="$start_raw"
        start_fmt="$(format_schedule_time "$start_raw" "${M[start]:-${S[start_time]:-}}")"
        if [[ -n "$start_fmt" ]]; then
          JOB_START_LOCAL["$uuid"]="$start_fmt"
          JOB_SCHEDULED_AT["$uuid"]="$start_fmt"
        fi
      elif [[ -n "${S[start_time]:-}" ]]; then
        when_fmt="$(format_schedule_time "${S[start_time]}" "${M[start]:-}")"
        if [[ -n "$when_fmt" ]]; then
          JOB_SCHEDULED_AT["$uuid"]="$when_fmt"
          JOB_START_LOCAL["$uuid"]="$when_fmt"
        fi
      fi
      if [[ -n "$end_raw" ]]; then
        JOB_END_RAW["$uuid"]="$end_raw"
        end_fmt="$(format_schedule_time "$end_raw" "${M[end]:-${S[end_time]:-}}")"
        if [[ -n "$end_fmt" ]]; then
          JOB_END_LOCAL["$uuid"]="$end_fmt"
        fi
      fi
    fi

    job_id=""
    job_id_full=""
    if [[ -n "$uuid" ]]; then
      job_id_full="$uuid"
      job_id="$(shorten_job "$uuid")"
    fi

    action="recording_started"
    case "$kind" in
      catchup) action="catchup_started" ;;
      movie)   action="movie_started" ;;
      series)  action="series_started" ;;
      recording|live) action="recording_started" ;;
      *) action="recording_started" ;;
    esac

    desc="${S[description]:-${S[desc]:-}}"
    year="${S[year]:-${S[releaseYear]:-}}"
    movie_type="${S[type]:-}"
    if [[ -n "$job_id_full" ]]; then
      if [[ -n "$desc" ]]; then
        JOB_DESC["$job_id_full"]="$desc"
        log "DEBUG: Stored JOB_DESC[$job_id_full]='${desc:0:50}...'"
      else
        log "DEBUG: No description found for $job_id_full (S[description]='${S[description]:-}', S[desc]='${S[desc]:-}')"
      fi
      if [[ -n "$year" ]]; then
        JOB_YEAR["$job_id_full"]="$year"
      fi
      if [[ -n "$movie_type" ]]; then
        JOB_TYPE["$job_id_full"]="$movie_type"
      fi
    fi
    start_raw=""
    if [[ -n "$job_id_full" ]]; then
      current_status="$(get_job_status "$job_id_full")"
      if [[ "$current_status" == "$action" ]]; then
        log "Skipping duplicate action '$action' for job $job_id_full"
        line_done; continue
      fi
      start_raw="${JOB_START_RAW[$job_id_full]:-}"
    fi
    if [[ -z "$start_raw" ]]; then
      if [[ "$kind" == "catchup" ]]; then
        start_raw="$(resolve_timestamp "${S[start_time]:-}" "${M[start]:-}")"
      else
        start_raw="$(resolve_timestamp "${M[start]:-}" "${S[start_time]:-}")"
      fi
    fi

    declare -a payload_args=()
    if [[ -n "$job_id_full" ]]; then
      payload_args+=(job_id "$job_id" job_id_full "$job_id_full")
    fi
    payload_args+=(program "$program")
    if [[ "$kind" != "movie" && -n "$channel" ]]; then
      payload_args+=(channel "$channel")
    fi
    start_fmt=""
    if [[ "$kind" != "movie" && -n "$start_raw" ]]; then
      payload_args+=(start "$start_raw")
      start_fmt="$(format_schedule_time "$start_raw" "${M[start]:-${S[start_time]:-}}")"
      if [[ -n "$start_fmt" ]]; then
        payload_args+=(start_local "$start_fmt")
        if [[ -n "$job_id_full" ]]; then
          JOB_START_LOCAL["$job_id_full"]="$start_fmt"
          JOB_SCHEDULED_AT["$job_id_full"]="$start_fmt"
        fi
      fi
      if [[ -n "$job_id_full" ]]; then
        JOB_START_RAW["$job_id_full"]="$start_raw"
      fi
    fi
    # Add end time to payload if available
    end_raw=""
    if [[ -n "$job_id_full" ]]; then
      end_raw="${JOB_END_RAW[$job_id_full]:-}"
    fi
    if [[ "$kind" != "movie" && -n "$end_raw" ]]; then
      payload_args+=(end "$end_raw")
      end_local="${JOB_END_LOCAL[$job_id_full]:-}"
      if [[ -n "$end_local" ]]; then
        payload_args+=(end_local "$end_local")
      fi
    fi
    if [[ -n "$desc" ]]; then
      payload_args+=(desc "$desc")
    fi
    if [[ "$kind" == "movie" ]]; then
      if [[ -n "$year" ]]; then
        payload_args+=(year "$year")
      fi
      if [[ -n "$movie_type" ]]; then
        payload_args+=(type "$movie_type")
      fi
    fi
    payload_args+=(file "$file")

    # Extract provider domain and stream ID from the ffmpeg wrapper log.
    # For catch-ups: timeshift URL has airtime + provider + stream_id
    # For live recordings: live URL has provider + stream_id
    # The stream_id resolves to an exact EPG channel via the Xtream API cache.
    if [[ -n "$job_id_full" ]]; then
      load_stream_meta "$job_id_full"
      [[ -n "${JOB_AIRTIME[$job_id_full]:-}" ]] && payload_args+=(airtime "${JOB_AIRTIME[$job_id_full]}")
      [[ -n "${JOB_PROVIDER[$job_id_full]:-}" ]] && payload_args+=(provider_domain "${JOB_PROVIDER[$job_id_full]}")
      [[ -n "${JOB_STREAM_ID[$job_id_full]:-}" ]] && payload_args+=(stream_id "${JOB_STREAM_ID[$job_id_full]}")
    fi

    if [[ "$action" == "recording_started" && -n "$job_id_full" ]]; then
      note_start "$job_id_full"
      if [[ -z "${JOB_LIVE_SENT[$job_id_full]:-}" ]]; then
        now_epoch="$(date +%s)"
        if [[ "$PENDING_LIVE_TS" -gt 0 && $((now_epoch - PENDING_LIVE_TS)) -gt 600 ]]; then
          PENDING_LIVE_PROGRAM=""
          PENDING_LIVE_CHANNEL=""
          PENDING_LIVE_TS=0
        fi
        if [[ -n "$PENDING_LIVE_PROGRAM" ]]; then
          prog_lower="${program,,}"
          pending_prog_lower="${PENDING_LIVE_PROGRAM,,}"
          chan_lower="${channel,,}"
          pending_chan_lower="${PENDING_LIVE_CHANNEL,,}"
          chan_match=0
          if [[ -z "$PENDING_LIVE_CHANNEL" ]]; then
            chan_match=1
          elif [[ "$chan_lower" == "$pending_chan_lower" ]]; then
            chan_match=1
          elif [[ "$chan_lower" == "unknown" ]]; then
            chan_match=1
          fi
          if [[ "$prog_lower" == "$pending_prog_lower" && "$chan_match" -eq 1 ]]; then
            when_fmt="${JOB_SCHEDULED_AT[$job_id_full]:-}"
            if [[ -z "$when_fmt" ]]; then
              if [[ -n "$start_fmt" ]]; then
                when_fmt="$start_fmt"
              elif [[ -n "$start_raw" ]]; then
                when_fmt="$(format_schedule_time "$start_raw" "${M[start]:-${S[start_time]:-}}")"
                [[ -z "$when_fmt" ]] && when_fmt="$start_raw"
              fi
            fi

            # Lookup schedule to get description for immediate recording notification
            # This must be done here because JOB_DESC hasn't been populated yet
            declare -A LIVE_SCHED=()
            while IFS='=' read -r k v; do
              [[ -z "$k" ]] && continue
              LIVE_SCHED["$k"]="$v"
            done < <(lookup_schedule "$job_id_full")
            live_desc="${LIVE_SCHED[description]:-${LIVE_SCHED[desc]:-}}"

            declare -a live_args=(job_id "$job_id" job_id_full "$job_id_full" program "$program")
            if [[ -n "$channel" ]]; then
              live_args+=(channel "$channel")
            fi
            if [[ -n "$when_fmt" ]]; then
              live_args+=(scheduled_at "$when_fmt")
            fi
            # Include description from schedule lookup (done above)
            if [[ -n "$live_desc" ]]; then
              live_args+=(desc "$live_desc")
              log "DEBUG: recording_live_started will include desc='${live_desc:0:50}...'"
            else
              log "DEBUG: recording_live_started has no description (live_desc is empty)"
            fi
            append_stream_meta live_args "$job_id_full"
            post_action "recording_live_started" "${live_args[@]}"
            set_job_status "$job_id_full" "recording_live_started"
            JOB_LIVE_SENT["$job_id_full"]=1
            PENDING_LIVE_PROGRAM=""
            PENDING_LIVE_CHANNEL=""
            PENDING_LIVE_TS=0
          fi
        fi
      fi
    fi

    post_action "$action" "${payload_args[@]}"
    if [[ -n "$job_id_full" ]]; then
      set_job_status "$job_id_full" "$action"
    fi
    line_done; continue
  fi

  # 4) Remux exit -> track status but don't send notification (remux delete will handle success case)
  if [[ "$line" =~ \[remux\]\ ffmpeg\ exited\ with\ code\ ([0-9]+)\ for\ (.+\.ts) ]]; then
    code="${BASH_REMATCH[1]}"; ts="${BASH_REMATCH[2]}"
    declare -A M=()
    while IFS='=' read -r k v; do M["$k"]="$v"; done < <(parse_ts_meta "$ts")
    uuid="${M[uuid]:-}"
    kind="${M[kind]:-recording}"

    # Skip remux notifications for movies - they'll be handled by SaveMovie event
    if [[ "$ts" == */Movies/* ]]; then
      kind="movie"
    fi
    if [[ "$kind" == "movie" ]]; then
      log "Skipping remux exit notification for movie (will use SaveMovie event): $ts"
      line_done; continue
    fi

    # Store exit code for potential failure notification, but don't send success notification yet
    # (remux delete will handle success; we only notify on failure here)

    program="${M[program]:-}"
    channel="${M[channel]:-}"

    if [[ -n "$uuid" ]]; then
      if [[ -z "$program" || "${program,,}" == "unknown" ]]; then
        program="${JOB_PROGRAM[$uuid]:-$program}"
      fi
      if [[ "$kind" == "movie" ]]; then
        channel=""
      elif [[ -z "$channel" || "${channel,,}" == "unknown" ]]; then
        channel="${JOB_CHANNEL[$uuid]:-$channel}"
      fi
    fi

    if [[ -n "$channel" ]]; then
      channel="$(clean_channel "$channel")"
    fi

    declare -A REMUX_SCHED=()
    if [[ -n "$uuid" ]]; then
      while IFS='=' read -r k v; do
        [[ -z "$k" ]] && continue
        REMUX_SCHED["$k"]="$v"
      done < <(lookup_schedule "$uuid")
    fi

    if [[ -n "$uuid" ]]; then
      remember_job "$uuid" "$kind" "$program" "$channel"
    fi

    # Store the remux exit code for validation when we see the delete event
    REMUX_EXIT_CODE["${ts##*/}"]="$code"

    # Only send notification on FAILURE (code != 0)
    # Success notifications will be sent by remux delete handler
    if [[ "$code" == "0" ]]; then
      log "Remux succeeded for $ts (code=$code), will wait for delete event to send notification"
      if [[ -n "$uuid" ]]; then
        remember_job "$uuid" "$kind" "$program" "$channel"
      fi
      line_done; continue
    fi

    # Failure case - send notification immediately
    final_file="$(final_media_path "$ts" "$code")"

    # Determine failure action by kind
    if [[ "$kind" == "catchup" ]]; then
      action="catchup_failed"
    elif [[ "$kind" == "movie" ]]; then
      action="movie_failed"
    elif [[ "$kind" == "series" ]]; then
      action="series_failed"
    else
      action="recording_failed"
    fi

    if [[ -n "$uuid" ]]; then
      desc="${REMUX_SCHED[description]:-${REMUX_SCHED[desc]:-}}"
      start_raw="${JOB_START_RAW[$uuid]:-${REMUX_SCHED[start_time]:-}}"
      if [[ -z "$start_raw" ]]; then
        start_raw="$(resolve_timestamp "${REMUX_SCHED[start_time]:-}" "${M[start]:-}")"
      fi
      start_local="${JOB_START_LOCAL[$uuid]:-${REMUX_SCHED[start_local]:-}}"

      declare -a args=(job_id "$(shorten_job "$uuid")" job_id_full "$uuid" exit_code "$code" program "$program")
      if [[ "$kind" != "movie" && -n "$channel" ]]; then
        args+=(channel "$channel")
      fi
      if [[ -n "$desc" ]]; then
        args+=(desc "$desc")
      fi
      if [[ "$kind" != "movie" && -n "$start_raw" ]]; then
        args+=(start "$start_raw")
        if [[ -z "$start_local" ]]; then
          start_local="$(format_schedule_time "$start_raw" "${REMUX_SCHED[start_time]:-${JOB_START_RAW[$uuid]:-}}")"
        fi
        JOB_START_RAW["$uuid"]="$start_raw"
      fi
      if [[ -n "$start_local" ]]; then
        args+=(start_local "$start_local")
        JOB_START_LOCAL["$uuid"]="$start_local"
        JOB_SCHEDULED_AT["$uuid"]="$start_local"
      fi
      args+=(file "$final_file")
      append_stream_meta args "$uuid"
      post_action "$action" "${args[@]}"
      set_job_status "$uuid" "$action"
    else
      declare -a args=(exit_code "$code" program "$program")
      if [[ -n "$channel" ]]; then
        args+=(channel "$channel")
      fi
      args+=(file "$final_file")
      post_action "$action" "${args[@]}"
    fi
    line_done; continue
  fi

  # 5) Remux delete -> send completion notification with .mkv file (but not for movies - they use SaveMovie event)
  if [[ "$line" =~ \[remux\]\ deleted:\ (.+\.ts) ]]; then
    ts="${BASH_REMATCH[1]}"

    # Parse metadata from .ts filename
    declare -A M=()
    while IFS='=' read -r k v; do M["$k"]="$v"; done < <(parse_ts_meta "$ts")
    uuid="${M[uuid]:-}"
    kind="${M[kind]:-recording}"

    # Validate the remux exit code - should have already seen a successful exit event
    # (the exit line logs a bare filename, the delete line a full path)
    ts_base="${ts##*/}"
    prior_exit_code="${REMUX_EXIT_CODE["$ts_base"]:-}"
    unset 'REMUX_EXIT_CODE[$ts_base]'

    # A recording whose source dropped continues in <name>.part2.ts, part3 ...
    part=""
    if [[ "$ts_base" =~ \.part([0-9]+)\.ts$ ]]; then part="${BASH_REMATCH[1]}"; fi
    if [[ -z "$prior_exit_code" ]]; then
      log "WARNING: Delete event for $ts but no prior exit event in logs"
    elif [[ "$prior_exit_code" != "0" ]]; then
      log "WARNING: Delete event for $ts but prior exit had code=$prior_exit_code (non-zero failure)"
    fi

    # Skip remux delete notifications for movies - they'll be handled by SaveMovie event
    if [[ "$ts" == */Movies/* ]]; then
      kind="movie"
    fi
    if [[ "$kind" == "movie" ]]; then
      log "Skipping remux delete notification for movie (will use SaveMovie event): $ts"
      line_done; continue
    fi

    program="${M[program]:-}"
    channel="${M[channel]:-}"

    # Get stored metadata
    if [[ -n "$uuid" ]]; then
      if [[ -z "$program" || "${program,,}" == "unknown" ]]; then
        program="${JOB_PROGRAM[$uuid]:-$program}"
      fi
      if [[ -z "$channel" || "${channel,,}" == "unknown" ]]; then
        channel="${JOB_CHANNEL[$uuid]:-$channel}"
      fi
    fi

    if [[ -n "$channel" ]]; then
      channel="$(clean_channel "$channel")"
    fi

    # Remux success assumed (deleted means successful remux)
    code="0"
    final_file="$(final_media_path "$ts" "$code")"

    # Validate that the .mkv file exists and is not empty before marking as success
    if [[ ! -f "$final_file" ]]; then
      log "ERROR: Remux delete event for $ts but .mkv file missing: $final_file"
      code="1"
    elif [[ ! -s "$final_file" ]]; then
      log "ERROR: Remux delete event for $ts but .mkv file is empty: $final_file"
      code="1"
    else
      # Log successful remux with file size
      file_size_bytes=$(stat -c%s "$final_file" 2>/dev/null || echo "unknown")
      log "Remux completed successfully: $final_file (size: $file_size_bytes bytes)"
    fi

    # Determine action based on success/failure
    if [[ "$code" != "0" ]]; then
      # Remux failed (file missing or empty)
      if [[ "$kind" == "catchup" ]]; then
        action="catchup_failed"
      elif [[ "$kind" == "movie" ]]; then
        action="movie_failed"
      elif [[ "$kind" == "series" ]]; then
        action="series_failed"
      else
        action="recording_failed"
      fi
    else
      # Remux succeeded
      if [[ "$kind" == "catchup" ]]; then
        action="catchup_completed"
      elif [[ "$kind" == "movie" ]]; then
        action="movie_completed"
      elif [[ "$kind" == "series" ]]; then
        action="series_completed"
      else
        action="recording_completed"
      fi
    fi

    # Send notification with complete metadata
    if [[ -n "$uuid" ]]; then
      # Check for duplicate notifications before sending
      # (recordings per file, as each part of an interrupted one is its own
      # file; the rest per job, as their own Save* handlers may have sent it)
      if [[ "${FILE_DONE["$ts_base"]:-}" == "$action" || ( "$kind" != "recording" && "$(get_job_status "$uuid")" == "$action" ) ]]; then
        log "Skipping duplicate action '$action' for $ts_base (already sent)"
        line_done; continue
      fi
      FILE_DONE["$ts_base"]="$action"

      # Lookup schedule to get description metadata
      declare -A REMUX_SCHED=()
      while IFS='=' read -r k v; do
        [[ -z "$k" ]] && continue
        REMUX_SCHED["$k"]="$v"
      done < <(lookup_schedule "$uuid")

      # Extract description from schedule (prefer stored JOB_DESC if available, as schedules.json may be cleared)
      desc="${JOB_DESC[$uuid]:-${REMUX_SCHED[description]:-${REMUX_SCHED[desc]:-}}}"
      log "DEBUG: $action - JOB_DESC[$uuid]='${JOB_DESC[$uuid]:-EMPTY}', REMUX_SCHED[description]='${REMUX_SCHED[description]:-EMPTY}', final desc='${desc:-EMPTY}'"
      if [[ -n "$desc" ]]; then
        log "DEBUG: $action will include desc='${desc:0:60}...'"
      else
        log "WARNING: $action has no description metadata (both JOB_DESC and REMUX_SCHED are empty)"
      fi

      # Use filename timestamp if available (more reliable than schedule data)
      start_raw="${JOB_START_RAW[$uuid]:-${M[start]:-}}"
      if [[ "$kind" == "movie" ]]; then
        start_raw=""
        start_local=""
      else
        if [[ -z "$start_raw" ]]; then
          start_raw="$(resolve_timestamp "${M[start]:-}" "${REMUX_SCHED[start_time]:-}")"
        fi
        start_local="${JOB_START_LOCAL[$uuid]:-}"
        if [[ -z "$start_local" && -n "$start_raw" ]]; then
          start_local="$(format_schedule_time "$start_raw" "${M[start]:-${REMUX_SCHED[start_time]:-${JOB_START_RAW[$uuid]:-}}}")"
        fi
      fi

      declare -a args=(job_id "$(shorten_job "$uuid")" job_id_full "$uuid" exit_code "$code" program "$program")
      if [[ "$kind" != "movie" && -n "$channel" ]]; then
        args+=(channel "$channel")
      fi
      if [[ -n "$desc" ]]; then
        args+=(desc "$desc")
      fi
      if [[ "$kind" != "movie" && -n "$start_raw" ]]; then
        args+=(start "$start_raw")
      fi
      if [[ "$kind" != "movie" && -n "$start_local" ]]; then
        args+=(start_local "$start_local")
      fi
      args+=(file "$final_file")
      [[ -n "$part" ]] && args+=(part "$part")
      [[ -n "${JOB_REC_FROM[$uuid]:-}" ]] && args+=(recorded_from "${JOB_REC_FROM[$uuid]}")
      if [[ -n "${JOB_USER_CANCEL[$uuid]:-}" ]]; then
        args+=(cancelled 1)
      elif [[ -n "${JOB_GAP[$uuid]:-}" ]]; then
        args+=(ended_early 1)  # dropped, and never came back
      fi
      append_stream_meta args "$uuid"
      post_action "$action" "${args[@]}"
      set_job_status "$uuid" "$action"

      # Clean up schedules.json for live recordings — movies/series have their
      # own SaveMovie / SaveTVSeries handlers that do this; live recordings don't.
      if [[ "$kind" == "recording" && ( "$action" == "recording_completed" || "$action" == "recording_failed" ) ]]; then
        log "$action: cleaning up schedule entry for job $uuid"
        delete_schedule_entry "$uuid"
      fi

      # Fire metadata_fixer scan synchronously on catchup/movie/series
      # completion so the channel-prefixed rename lands immediately instead
      # of waiting up to 60s for the next polling tick. Backgrounded so it
      # cannot block log_monitor's main loop.
      if [[ "$action" == "catchup_completed" || "$action" == "movie_completed" || "$action" == "series_completed" ]]; then
        log "$action: triggering immediate metadata_fixer scan for $uuid"
        (
          python3 -c "
import sys
sys.path.insert(0, '/opt/scripts')
from metadata_fixer import scan, recover_orphan_sidecars
scan()
recover_orphan_sidecars()
" 2>&1 | while IFS= read -r line; do log "[metadata_fixer-trigger] $line"; done
        ) &
        disown 2>/dev/null || true
      fi
    fi

    line_done; continue
  fi

  # 5a) Live recordings that are not getting any video. The CLI (2.0.7+) keeps
  # retrying on its own and ends with a normal "completed", so without these the
  # owner never hears about the gap, or that nothing was recorded at all.
  if [[ "$line" =~ Cancelling\ scheduled\ live\ TV\ recording\ ([A-Fa-f0-9-]{36}) ]]; then
    JOB_USER_CANCEL["${BASH_REMATCH[1]}"]=1
    line_done; continue
  fi

  if [[ "$line" =~ \[recordings\]\ job\ ([A-Fa-f0-9-]{36})\ \"(.*)\":?\ (.+)$ ]]; then
    job="${BASH_REMATCH[1]}"; job_title="${BASH_REMATCH[2]}"; what="${BASH_REMATCH[3]}"
    action=""; detail=""; reason=""
    if [[ "$what" =~ Error\ opening\ input\ files:\ (.*)\)\ —\ trying\ again ]]; then
      reason="${BASH_REMATCH[1]}"
      JOB_LAST_ERROR["$job"]="$reason"
    fi

    if [[ "$what" == *"is recording after"* || "$what" == "is recording"* || "$what" =~ ^part\ [0-9]+\ is\ recording ]]; then
      if [[ "${JOB_GAP[$job]:-}" == "told" ]]; then
        action="recording_resumed"
        [[ "$what" =~ —\ (.+)$ ]] && detail="Recording again ${BASH_REMATCH[1]}"
      fi
      unset 'JOB_GAP[$job]'
    elif [[ -z "${JOB_GAP[$job]:-}" ]]; then
      # A drop is reported at once: it splits the file. A source that has not
      # answered yet gets two tries first, which covers most slow starts.
      if [[ "$what" =~ source\ dropped.*carrying\ on\ into\ part\ ([0-9]+) ]]; then
        action="recording_interrupted"
        detail="The stream dropped. Still trying; the rest will be saved as part ${BASH_REMATCH[1]}."
        [[ "$what" =~ :\ ([^/]+\.ts)$ ]] && JOB_GAP_FILE["$job"]="${BASH_REMATCH[1]}"
      elif [[ "$what" =~ nothing\ to\ record\ came\ from\ the\ source.*\(try\ ([0-9]+)\) ]] && (( BASH_REMATCH[1] >= 3 )); then
        action="recording_interrupted"
        detail="Nothing is being recorded yet: the provider is not sending video. Still trying."
      fi
      if [[ -n "$action" ]]; then
        JOB_GAP_COUNT["$job"]=$(( ${JOB_GAP_COUNT[$job]:-0} + 1 ))
        if (( JOB_GAP_COUNT[$job] > MAX_GAP_NOTICES )); then
          log "Not sending $action for job $job (already sent $MAX_GAP_NOTICES)"
          action=""
          JOB_GAP["$job"]="quiet"
        else
          JOB_GAP["$job"]="told"
        fi
      fi
    fi

    if [[ -n "$action" ]]; then
      declare -a gap_args=(job_id "$(shorten_job "$job")" job_id_full "$job" program "${JOB_PROGRAM[$job]:-$job_title}")
      [[ -n "${JOB_CHANNEL[$job]:-}" ]] && gap_args+=(channel "${JOB_CHANNEL[$job]}")
      [[ -n "$detail" ]] && gap_args+=(detail "$detail")
      [[ -n "$reason" ]] && gap_args+=(error "$reason")
      post_action "$action" "${gap_args[@]}"
    fi
    line_done; continue
  fi

  # Gave up with no file at all. "[finalize] ... nothing usable" only comes at
  # the scheduled end, so it is the backstop for anything the first line missed.
  no_output=""
  if [[ "$line" =~ \[saveLiveWithFFmpeg\]\ job\ ([A-Fa-f0-9-]{36})\ produced\ NO\ output\ file\ \(exit\ code\ ([0-9]+)\):\ (.+\.ts) ]]; then
    no_output="${BASH_REMATCH[1]}"; code="${BASH_REMATCH[2]}"; file="${BASH_REMATCH[3]}"
  elif [[ "$line" =~ \[finalize\]\ job\ ([A-Fa-f0-9-]{36}):\ nothing\ usable\ was\ recorded\ \([^\)]*\):\ (.+\.ts) ]]; then
    no_output="${BASH_REMATCH[1]}"; code=""; file="${BASH_REMATCH[2]}"
    # Catch-ups report their own failure through their exit code.
    [[ "${JOB_KIND[${no_output}]:-}" == "recording" ]] || no_output=""
  fi
  if [[ -n "$no_output" ]]; then
    job="$no_output"
    status="$(get_job_status "$job")"
    if [[ "$file" =~ \.part[0-9]+\.ts$ ]]; then
      log "No usable file for a later part of job $job; the earlier part still completes: $file"
    elif [[ -n "${JOB_USER_CANCEL[$job]:-}" || "$status" == *_failed || "$status" == *_completed || "$status" == "recording_cancelled" ]]; then
      log "No usable file for job $job, already handled (status=${status:-none}, cancelled=${JOB_USER_CANCEL[$job]:-0})"
    else
      declare -A M=()
      while IFS='=' read -r k v; do M["$k"]="$v"; done < <(parse_ts_meta "$file")
      program="${JOB_PROGRAM[$job]:-${M[program]:-Unknown}}"
      channel="${JOB_CHANNEL[$job]:-$(clean_channel "${M[channel]:-}")}"
      declare -a fail_args=(job_id "$(shorten_job "$job")" job_id_full "$job" program "$program" file "$file")
      [[ -n "$channel" ]] && fail_args+=(channel "$channel")
      [[ -n "$code" ]] && fail_args+=(exit_code "$code")
      fail_args+=(error "Nothing was recorded${JOB_LAST_ERROR[$job]:+: ${JOB_LAST_ERROR[$job]}}")
      post_action "recording_failed" "${fail_args[@]}"
      set_job_status "$job" "recording_failed"
      unset 'JOB_GAP[$job]'
    fi
    line_done; continue
  fi

  # 5b) Comskip finished -> notify on commercial-detection completion/failure
  # (mirrors uhf-server 2.0.0's per-recording push notification when comskip finishes)
  if [[ "$line" =~ \[comskip\]\ finished\ (.+\.mkv)\ code=([0-9]+)\ edl=(true|false) ]]; then
    file="${BASH_REMATCH[1]}"; code="${BASH_REMATCH[2]}"; edl="${BASH_REMATCH[3]}"

    declare -A M=()
    while IFS='=' read -r k v; do M["$k"]="$v"; done < <(parse_ts_meta "$file")
    uuid="${M[uuid]:-}"
    program="${M[program]:-}"
    channel="${M[channel]:-}"

    if [[ -n "$uuid" ]]; then
      if [[ -z "$program" || "${program,,}" == "unknown" ]]; then
        program="${JOB_PROGRAM[$uuid]:-$program}"
      fi
      if [[ -z "$channel" || "${channel,,}" == "unknown" ]]; then
        channel="${JOB_CHANNEL[$uuid]:-$channel}"
      fi
    fi
    [[ -n "$channel" ]] && channel="$(clean_channel "$channel")"

    # Comskip exits 1 when it ran fine and found no commercials. The CLI still
    # says edl=true then (the .edl exists but is empty). Real errors give other
    # codes (255 unreadable file, 137 killed) or write no .edl.
    if [[ "$code" == "0" ]]; then
      action="comskip_completed"
    elif [[ "$code" == "1" && "$edl" == "true" ]]; then
      action="comskip_completed"
      edl="false"
    else
      action="comskip_failed"
    fi

    declare -a payload_args=(exit_code "$code" edl "$edl" file "$file")
    if [[ "$file" =~ \.part([0-9]+)\.mkv$ ]]; then payload_args+=(part "${BASH_REMATCH[1]}"); fi
    if [[ -n "$uuid" ]]; then
      payload_args+=(job_id "$(shorten_job "$uuid")" job_id_full "$uuid")
      # Lets the webhook resolve the real channel/airtime (catch-up filenames
      # have no channel segment, so otherwise it can only guess by title).
      append_stream_meta payload_args "$uuid"
    fi
    [[ -n "$program" ]] && payload_args+=(program "$program")
    [[ -n "$channel" ]] && payload_args+=(channel "$channel")

    post_action "$action" "${payload_args[@]}"
    log "comskip finished: file=$file code=$code edl=$edl action=$action"
    line_done; continue
  fi

  # 6) Immediate schedule start (explicit program/channel in log)
  if [[ "$line" =~ \[/ScheduleRecording\]\ immediate\ branch:\ starting\ recording\ now\ for\ (.+)\ on\ (.+)$ ]]; then
    log "immediate branch matched: $line"
    prog="$(echo "${BASH_REMATCH[1]}" | trim)"
    chan_raw="$(echo "${BASH_REMATCH[2]}" | trim)"
    chan="$(clean_channel "$chan_raw")"

    job_info="$(find_live_job "$prog" "$chan")"
    declare -A LIVE=()
    if [[ -n "$job_info" ]]; then
      while IFS='=' read -r k v; do
        [[ -z "$k" ]] && continue
        LIVE["$k"]="$v"
      done <<< "$job_info"
    fi

    job_uuid="${LIVE[job_id]:-}"
    sched_raw="${LIVE[start]:-}"

    if [[ -n "$job_uuid" ]]; then
      remember_job "$job_uuid" "recording" "$prog" "$chan"
      JOB_LIVE_SENT["$job_uuid"]=1
    when_resolved="$(resolve_timestamp "$sched_raw" "${JOB_START_RAW[$job_uuid]:-${JOB_SCHEDULED_AT[$job_uuid]:-}}")"
    when_fmt="$(format_schedule_time "$when_resolved" "$sched_raw")"
      [[ -z "$when_fmt" ]] && when_fmt="$sched_raw"
      declare -a imm_args=(job_id "$(shorten_job "$job_uuid")" job_id_full "$job_uuid" program "$prog" channel "$chan" scheduled_at "$when_fmt")
      append_stream_meta imm_args "$job_uuid"
      post_action "recording_live_started" "${imm_args[@]}"
      set_job_status "$job_uuid" "recording_live_started"
      PENDING_LIVE_PROGRAM=""
      PENDING_LIVE_CHANNEL=""
      PENDING_LIVE_TS=0
    else
      PENDING_LIVE_PROGRAM="$prog"
      PENDING_LIVE_CHANNEL="$chan"
      PENDING_LIVE_TS="$(date +%s)"
      log "deferring live start notification until job-id is known (program='$prog', channel='$chan')"
    fi
    line_done; continue
  fi

  if [[ "$line" =~ \[/ScheduleRecording\]\ scheduling\ stop_([A-Fa-f0-9-]+)\ at\ ([^[:space:]]+) ]]; then
    log "scheduling stop matched: $line"
    job_uuid="${BASH_REMATCH[1]}"
    when="${BASH_REMATCH[2]}"

    declare -A INFO=()
    while IFS='=' read -r k v; do
      if [[ -n "$k" ]]; then
        INFO["$k"]="$v"
      fi
    done < <(resolve_job_meta "$job_uuid")

    [[ -n "$PENDING_LIVE_PROGRAM" ]] && note_start "$job_uuid"
    prog="${PENDING_LIVE_PROGRAM:-${INFO[program]:-Unknown}}"
    chan="${PENDING_LIVE_CHANNEL:-${INFO[channel]:-Unknown}}"
    prog="$(printf '%s' "$prog" | trim)"
    chan="$(printf '%s' "$chan" | trim)"
    chan="$(clean_channel "$chan")"

    remember_job "$job_uuid" "recording" "$prog" "$chan"

    # $when is when the recording ENDS. The start time was set by the
    # "scheduling start_" line just before; do not overwrite it.
    if [[ -z "${JOB_END_RAW[$job_uuid]:-}" ]]; then
      when_resolved="$(resolve_timestamp "$when" "")"
      when_fmt="$(format_schedule_time "$when_resolved" "$when")"
      JOB_END_RAW["$job_uuid"]="$when_resolved"
      JOB_END_LOCAL["$job_uuid"]="${when_fmt:-$when_resolved}"
    fi
    if [[ "$(get_job_status "$job_uuid")" != "recording_scheduled" ]]; then
      set_job_status "$job_uuid" "recording_scheduled"
    fi

    PENDING_LIVE_PROGRAM=""
    PENDING_LIVE_CHANNEL=""
    line_done; continue
  fi

  if [[ "$line" =~ \[/ScheduleRecording\]\ scheduled\ branch:\ scheduling\ start_([A-Fa-f0-9-]+)\ at\ ([^[:space:]]+) ]]; then
    log "scheduled branch matched: $line"
    job="${BASH_REMATCH[1]}"
    when="${BASH_REMATCH[2]}"
    declare -A S=()
    while IFS='=' read -r k v; do
      if [[ -n "$k" ]]; then
        S["$k"]="$v"
      fi
    done < <(lookup_schedule "$job")
    prog="$(printf '%s' "${S[program]:-Unknown}" | trim)"
    chan="$(printf '%s' "${S[channel]:-Unknown}" | trim)"
    chan="$(clean_channel "$chan")"
    when_raw="$(printf '%s' "${S[start_time]:-$when}" | trim)"
    when_resolved="$(resolve_timestamp "$when_raw" "${JOB_SCHEDULED_AT[$job]:-${JOB_START_RAW[$job]:-}}")"
    formatted_when="$(format_schedule_time "$when_resolved" "$when_raw")"
    [[ -z "$formatted_when" ]] && formatted_when="$when_resolved"

    # Process end time if available
    end_raw="$(printf '%s' "${S[end_time]:-}" | trim)"
    end_resolved=""
    formatted_end=""
    if [[ -n "$end_raw" ]]; then
      end_resolved="$(resolve_timestamp "$end_raw" "")"
      formatted_end="$(format_schedule_time "$end_resolved" "$end_raw")"
      [[ -z "$formatted_end" ]] && formatted_end="$end_resolved"
    fi

    remember_job "$job" "recording" "$prog" "$chan"
    JOB_SCHEDULED_AT["$job"]="$formatted_when"
    JOB_START_RAW["$job"]="$when_resolved"
    if [[ -n "$end_resolved" ]]; then
      JOB_END_RAW["$job"]="$end_resolved"
      JOB_END_LOCAL["$job"]="$formatted_end"
    fi

    # Send notification with both raw timestamp (for EPG lookup) and formatted time (for display)
    log "DEBUG: when_raw='$when_raw' when_resolved='$when_resolved' formatted_when='$formatted_when'"
    log "DEBUG: end_raw='$end_raw' end_resolved='$end_resolved' formatted_end='$formatted_end'"
    declare -a sched_args=(job_id "$(shorten_job "$job")" job_id_full "$job" program "$prog" channel "$chan")
    if [[ -n "$when_resolved" ]]; then
      sched_args+=(start "$when_resolved")
      log "DEBUG: Added start=$when_resolved to notification"
    else
      log "DEBUG: when_resolved is empty, cannot add start timestamp"
    fi
    if [[ -n "$formatted_when" ]]; then
      sched_args+=(scheduled_at "$formatted_when")
    fi
    if [[ -n "$end_resolved" ]]; then
      sched_args+=(end "$end_resolved")
      log "DEBUG: Added end=$end_resolved to notification"
    fi
    if [[ -n "$formatted_end" ]]; then
      sched_args+=(end_local "$formatted_end")
      log "DEBUG: Added end_local=$formatted_end to notification"
    fi
    post_action "recording_scheduled" "${sched_args[@]}"
    set_job_status "$job" "recording_scheduled"
    line_done; continue
  fi

  if [[ "$line" =~ \[saveLiveWithFFmpeg\]\ suppressed\ exit\ for\ cancelled\ job\ ([A-Za-z0-9-]+),\ code=([0-9-]+) ]]; then
    job="${BASH_REMATCH[1]}"
    code="${BASH_REMATCH[2]}"
    if [[ "$code" == "0" ]]; then
      log "skipping cancellation notice for job $job (exit code=0)"
      line_done; continue
    fi
    status="$(get_job_status "$job")"
    if [[ "$status" == "recording_completed" || "$status" == "recording_failed" ]]; then
      log "suppressing cancellation notice for completed job $job (code=$code)"
      line_done; continue
    fi
    if [[ "$status" == "recording_cancelled" ]]; then
      log "deduplicating cancellation notice for job $job"
      line_done; continue
    fi
    program="${JOB_PROGRAM[$job]:-Unknown}"
    channel="${JOB_CHANNEL[$job]:-Unknown}"
    if [[ "$program" == "Unknown" || "$channel" == "Unknown" ]]; then
      declare -A BACK=()
      while IFS='=' read -r k v; do BACK["$k"]="$v"; done < <(recover_job_meta "$job")
      [[ "$program" == "Unknown" || -z "$program" ]] && program="${BACK[program]:-$program}"
      [[ "$channel" == "Unknown" || -z "$channel" ]] && channel="${BACK[channel]:-$channel}"
    fi
    channel="$(clean_channel "$channel")"
    remember_job "$job" "recording" "$program" "$channel"
    post_action "recording_cancelled" job_id "$(shorten_job "$job")" job_id_full "$job" exit_code "$code" program "$program" channel "$channel"
    set_job_status "$job" "recording_cancelled"
    log "recording_cancelled: cleaning up schedule entry for job $job"
    delete_schedule_entry "$job"
    line_done; continue
  fi

  # Match movie exit events — old format: [SaveMovie] process closed for job ...: code=N, signal=S, filename=F, programme_name=P
  #                          new format: [ScheduleMovie] ffmpeg exited for job ...: code=N, signal=S
  if [[ "$line" =~ \[/?SaveMovie\]\ process\ closed\ for\ job\ ([A-Za-z0-9-]+):\ code=([0-9-]+),\ signal=([^,]*),\ filename=([^,]+),\ programme_name=(.+)$ ]] || \
     [[ "$line" =~ \[[^]]+\]\ \[/?SaveMovie\]\ process\ closed\ for\ job\ ([A-Za-z0-9-]+):\ code=([0-9-]+),\ signal=([^,]*),\ filename=([^,]+),\ programme_name=(.+)$ ]] || \
     [[ "$line" =~ \[ScheduleMovie\]\ ffmpeg\ exited\ for\ job\ ([A-Za-z0-9-]+):\ code=([0-9-]+),\ signal=(.+)$ ]]; then
    job="${BASH_REMATCH[1]}"
    code="${BASH_REMATCH[2]}"
    file="${BASH_REMATCH[4]:-${JOB_FILE[$job]:-}}"
    program_raw="${BASH_REMATCH[5]:-${JOB_PROGRAM[$job]:-}}"
    program="$(printf '%s' "$program_raw" | trim)"

    current_status="$(get_job_status "$job")"
    if [[ "$current_status" == "movie_completed" || "$current_status" == "movie_failed" ]]; then
      log "SaveMovie: Detected duplicate event for job $job (already $current_status)"
      if [[ "$code" == "0" ]]; then
        log "SaveMovie: Attempting cleanup on duplicate for job $job (exit_code=0)"
        delete_schedule_entry "$job"
        log "SaveMovie: Cleanup completed on duplicate for job $job"
      fi
      line_done; continue
    fi

    declare -A SCHED=()
    while IFS='=' read -r k v; do
      [[ -z "$k" ]] && continue
      SCHED["$k"]="$v"
    done < <(lookup_schedule "$job" "$file")

    if [[ -z "$program" || "${program,,}" == "unknown" ]]; then
      program="${SCHED[program]:-$program}"
    fi
    [[ -z "$program" ]] && program="Unknown"

    channel=""

    remember_job "$job" "movie" "$program" "$channel"
    if [[ -n "${SCHED[start_time]:-}" ]]; then
      when_resolved="$(resolve_timestamp "${SCHED[start_time]}" "${JOB_START_RAW[$job]:-}")"
      when_fmt="$(format_schedule_time "$when_resolved" "${SCHED[start_time]}")"
      [[ -n "$when_fmt" ]] && JOB_SCHEDULED_AT["$job"]="$when_fmt"
    fi

    action="movie_completed"
    [[ "$code" != "0" ]] && action="movie_failed"

    if [[ "$file" != /* ]]; then
      file="/root/SnappierServer/Movies/$file"
    fi

    desc="${SCHED[description]:-${SCHED[desc]:-}}"
    year="${SCHED[year]:-${SCHED[releaseYear]:-}}"
    movie_type="${SCHED[type]:-}"

    if [[ -n "$desc" ]]; then
      JOB_DESC["$job"]="$desc"
    fi
    if [[ -n "$year" ]]; then
      JOB_YEAR["$job"]="$year"
    fi
    if [[ -n "$movie_type" ]]; then
      JOB_TYPE["$job"]="$movie_type"
    fi

    declare -a args=(job_id "$(shorten_job "$job")" job_id_full "$job" exit_code "$code" program "$program")
    if [[ -n "$channel" ]]; then
      args+=(channel "$channel")
    fi
    if [[ -n "$desc" ]]; then
      args+=(desc "$desc")
    fi
    if [[ -n "$year" ]]; then
      args+=(year "$year")
    fi
    if [[ -n "$movie_type" ]]; then
      args+=(type "$movie_type")
    fi
    args+=(file "$file")
    append_stream_meta args "$job"

    post_action "$action" "${args[@]}"
    set_job_status "$job" "$action"
    if [[ "$code" == "0" ]]; then
      log "SaveMovie: Attempting cleanup for job $job (exit_code=0)"
      delete_schedule_entry "$job"
      log "SaveMovie: Cleanup completed for job $job"
    else
      log "SaveMovie: Skipping cleanup for job $job (exit_code=$code)"
    fi
    line_done; continue
  fi

  # ============ SaveTVSeries starting handler ============
  # Example: [/SaveTVSeries] starting TV series "Tulsa King (2022)" episode "S1E5 - Token Joe" download (job-id: 78bdbbac-8937-469c-ae95-d731a74e78e9)
  if [[ "$line" =~ \[/SaveTVSeries\]\ starting\ TV\ series\ \"([^\"]+)\"\ episode\ \"([^\"]+)\"\ download\ \(job-id:\ ([A-Za-z0-9-]+)\) ]]; then
    series_name="${BASH_REMATCH[1]}"
    episode="${BASH_REMATCH[2]}"
    job="${BASH_REMATCH[3]}"

    log "SaveTVSeries starting: series='$series_name' episode='$episode' job=$job"

    # Build args array - no channel for VOD items
    args=(job_id "$(shorten_job "$job")" job_id_full "$job" program "$series_name" episode "$episode")

    post_action "series_started" "${args[@]}"
    set_job_status "$job" "series_started"
    line_done; continue
  fi

  # ============ SaveTVSeries finished handler ============
  # Example: [/SaveTVSeries] TV series "Tulsa King (2022)" episode "S1E2 - Center of the Universe" download finished (job-id: 3b0d1008-ba5d-4005-8604-961a44b83fbf) with code=0, signal=null
  if [[ "$line" =~ \[/SaveTVSeries\]\ TV\ series\ \"([^\"]+)\"\ episode\ \"([^\"]+)\"\ download\ finished\ \(job-id:\ ([A-Za-z0-9-]+)\)\ with\ code=([0-9-]+) ]]; then
    series_name="${BASH_REMATCH[1]}"
    episode="${BASH_REMATCH[2]}"
    job="${BASH_REMATCH[3]}"
    code="${BASH_REMATCH[4]}"

    log "SaveTVSeries event: series='$series_name' episode='$episode' job=$job code=$code"

    action="series_completed"
    if [[ "$code" != "0" ]]; then
      action="series_failed"
    fi

    # Try to find the series file
    file=""
    if [[ -d "$SERIES_DIR" ]]; then
      # Look for files with this job ID (exclude metadata files)
      found=$(find "$SERIES_DIR" -type f -name "*${job}*" ! -name "*.meta.json" 2>/dev/null | head -1 || true)
      if [[ -n "$found" ]]; then
        file="$found"
        log "Found series file: $file"
      fi
    fi

    # Lookup schedule metadata
    declare -A META=()
    while IFS='=' read -r k v; do
      if [[ -n "$k" ]]; then
        META["$k"]="$v"
      fi
    done < <(lookup_schedule "$job" "$file")

    # For series, Snappier stores series name in channel and episode in program
    # Use channel as the series name if available, otherwise use parsed series_name
    program="${META[channel]:-$series_name}"

    # Build args array - no channel for VOD items
    args=(job_id "$(shorten_job "$job")" job_id_full "$job" program "$program" episode "$episode")
    if [[ -n "$file" ]]; then
      args+=(file "$file")
    fi
    if [[ "$code" != "0" ]]; then
      args+=(exit_code "$code")
    fi
    append_stream_meta args "$job"

    post_action "$action" "${args[@]}"
    set_job_status "$job" "$action"
    if [[ "$code" == "0" ]]; then
      delete_schedule_entry "$job"
    fi
    line_done; continue
  fi

  # Match "scheduled job callback: starting" messages (when scheduled recording actually begins in v1.3.1+)
  if [[ "$line" =~ \[/ScheduleRecording\]\ scheduled\ job\ callback:\ starting[[:space:]]*([^[:space:]].*?)?\ on\ (.+)\ \(job-id:\ ([A-Za-z0-9-]+)\) ]]; then
    prog="${BASH_REMATCH[1]}"
    chan_raw="${BASH_REMATCH[2]}"
    job="${BASH_REMATCH[3]}"

    log "scheduled job callback matched for job $job"
    prog="$(printf '%s' "$prog" | trim)"
    chan="$(printf '%s' "$chan_raw" | trim)"
    chan="$(clean_channel "$chan")"

    # Send recording_started notification with scheduled time info
    when_fmt="${JOB_SCHEDULED_AT[$job]:-}"
    start_raw="${JOB_START_RAW[$job]:-}"

    # Prefer schedule/job metadata when callback line omits program/channel
    if [[ -z "$prog" || "${prog,,}" == "unknown" ]]; then
      fallback_prog="${JOB_PROGRAM[$job]:-}"
      if [[ -n "$fallback_prog" ]]; then
        prog="$(printf '%s' "$fallback_prog" | trim)"
      else
        prog="Unknown"
      fi
    fi
    if [[ -z "$chan" || "${chan,,}" == "unknown" ]]; then
      fallback_chan="${JOB_CHANNEL[$job]:-}"
      if [[ -n "$fallback_chan" ]]; then
        chan="$(printf '%s' "$fallback_chan" | trim)"
      fi
      chan="$(clean_channel "$chan")"
      [[ -z "$chan" ]] && chan="Unknown"
    fi
    remember_job "$job" "recording" "$prog" "$chan"

    declare -a args=(job_id "$(shorten_job "$job")" job_id_full "$job" program "$prog" channel "$chan")
    if [[ -n "$start_raw" ]]; then
      args+=(start "$start_raw")
    fi
    if [[ -n "$when_fmt" ]]; then
      args+=(start_local "$when_fmt")
    fi

    post_action "recording_started" "${args[@]}"
    set_job_status "$job" "recording_started"
    line_done; continue
  fi

  if [[ "$line_lower" == *"scheduled job start_"* ]]; then
    if [[ "$line" =~ start_([A-Za-z0-9-]+) ]]; then
      job="${BASH_REMATCH[1]}"

      # Don't send notification here if we already sent recording_live_started
      if [[ -n "${JOB_LIVE_SENT[$job]:-}" ]]; then
        log "Skipping scheduled job notification - already sent recording_live_started for job $job"
        line_done; continue
      fi

      declare -A INFO=()
      while IFS='=' read -r k v; do
        if [[ -n "$k" ]]; then
          INFO["$k"]="$v"
        fi
      done < <(resolve_job_meta "$job")
      program="$(printf '%s' "${INFO[program]:-Unknown}" | trim)"
      channel="$(printf '%s' "${INFO[channel]:-Unknown}" | trim)"

      if [[ -z "$program" || "${program,,}" == "unknown" ]]; then
        fallback_prog="${JOB_PROGRAM[$job]:-}"
        if [[ -n "$fallback_prog" ]]; then
          program="$(printf '%s' "$fallback_prog" | trim)"
        else
          program="Unknown"
        fi
      fi
      if [[ -z "$channel" || "${channel,,}" == "unknown" ]]; then
        fallback_chan="${JOB_CHANNEL[$job]:-}"
        if [[ -n "$fallback_chan" ]]; then
          channel="$(printf '%s' "$fallback_chan" | trim)"
        fi
      fi
      channel="$(clean_channel "$channel")"
      [[ -z "$channel" ]] && channel="Unknown"
      remember_job "$job" "recording" "$program" "$channel"

      if [[ "$line_lower" == *"start successfully"* ]]; then
        # Send recording_started notification (not recording_job_started)
        # This is the actual recording beginning
        when_fmt="${JOB_SCHEDULED_AT[$job]:-}"
        start_raw="${JOB_START_RAW[$job]:-}"

        declare -a args=(job_id "$(shorten_job "$job")" job_id_full "$job" program "$program" channel "$channel")
        if [[ -n "$start_raw" ]]; then
          args+=(start "$start_raw")
        fi
        if [[ -n "$when_fmt" ]]; then
          args+=(start_local "$when_fmt")
        fi

        post_action "recording_started" "${args[@]}"
        set_job_status "$job" "recording_started"
        line_done; continue
      fi

      if [[ "$line_lower" == *"completed successfully"* ]]; then
        # This is just job scheduling completion, not recording completion
        # Don't send a notification for this
        log "Scheduled job completed successfully (job setup): $job"
        line_done; continue
      fi
    fi
  fi

  # (Optional) You can add a matcher for a “scheduled successfully” future branch once you see its exact log text.
  # Example placeholder (disabled):
  # if [[ "$line" =~ \[/ScheduleRecording\]\ scheduled\ successfully\ for\ (.+)\ on\ (.+)\ at\ (.+)$ ]]; then
  #   prog="$(echo "${BASH_REMATCH[1]}" | trim)"
  #   chan="$(echo "${BASH_REMATCH[2]}" | trim)"
  #   when="$(echo "${BASH_REMATCH[3]}" | trim)"
  #   post_action "recording_scheduled" program "$prog" channel "$chan" scheduled_at "$when"
  #   line_done; continue
  # fi

  line_done
done < <(exec python3 "$(dirname "$0")/log_follow.py" "$LOG_FILE" "$RESUME")
