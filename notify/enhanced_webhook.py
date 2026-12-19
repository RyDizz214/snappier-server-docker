from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import JSONResponse
import json, os, time, urllib.parse, re, logging, subprocess, sys
from datetime import datetime, timezone, timedelta
from collections import OrderedDict, deque
import httpx
import asyncio
import aiofiles

def _str(val):
    """Safely extract a string from EPG fields that may be a plain string or
    a dict like {"_": "text", "lang": "en"} (XMLTV lang-tagged format)."""
    if val is None:
        return ''
    if isinstance(val, str):
        return val
    if isinstance(val, dict):
        return val.get('_') or val.get('value') or next(
            (v for v in val.values() if isinstance(v, str) and v), '')
    return str(val)

# Structured logging setup
class StructuredLogger:
    """Structured logging with levels for better observability"""
    def __init__(self, name):
        self.name = name
        self.log_level = os.environ.get('WEBHOOK_LOG_LEVEL', 'INFO').upper()
        self.levels = {'DEBUG': 0, 'INFO': 1, 'WARNING': 2, 'ERROR': 3}
        self.current_level = self.levels.get(self.log_level, 1)

    def _format(self, level, msg, extra=None):
        ts = datetime.now(timezone.utc).isoformat()
        parts = [f"[{ts}]", f"[{self.name}]", f"[{level}]", msg]
        if extra:
            parts.append(f"| {extra}")
        return " ".join(parts)

    def debug(self, msg, extra=None):
        if self.levels.get('DEBUG', 0) >= self.current_level:
            print(self._format("DEBUG", msg, extra), flush=True)

    def info(self, msg, extra=None):
        if self.levels.get('INFO', 1) >= self.current_level:
            print(self._format("INFO", msg, extra), flush=True)

    def warning(self, msg, extra=None):
        if self.levels.get('WARNING', 2) >= self.current_level:
            print(self._format("WARNING", msg, extra), file=sys.stderr, flush=True)

    def error(self, msg, extra=None):
        if self.levels.get('ERROR', 3) >= self.current_level:
            print(self._format("ERROR", msg, extra), file=sys.stderr, flush=True)

logger = StructuredLogger("webhook")

# Import TMDB helper
try:
    from tmdb_helper import enrich_movie_metadata, enrich_series_metadata
    TMDB_AVAILABLE = True
except ImportError:
    TMDB_AVAILABLE = False
    logger.warning("TMDB helper not available", "Movie/series metadata enrichment disabled")

# Notification deduplication cache (TTL-based)
# Prevents duplicate notifications from being processed within a 60-second window
import hashlib
_notification_cache = OrderedDict()  # Track recent notifications with timestamp
NOTIFICATION_DEDUP_WINDOW = 60  # seconds

def _notification_key(action, job_id_full, file_path):
    return hashlib.md5(f"{action}:{job_id_full}:{file_path}".encode()).hexdigest()


def _check_and_record_notification(action, job_id_full, file_path):
    """
    Check if notification was recently sent, and record it if not.
    Returns: (is_duplicate, time_since_last)
    """
    # Create dedup key from action + full job ID + file path
    dedup_key = _notification_key(action, job_id_full, file_path)

    current_time = time.time()

    # Check if we've seen this notification recently
    if dedup_key in _notification_cache:
        last_sent = _notification_cache[dedup_key]
        elapsed = current_time - last_sent

        if elapsed < NOTIFICATION_DEDUP_WINDOW:
            return (True, elapsed)  # Is a duplicate

        # Remove old entry if outside window
        del _notification_cache[dedup_key]

    # Record this notification
    _notification_cache[dedup_key] = current_time

    # Keep cache size bounded (remove oldest entries if > 1000)
    while len(_notification_cache) > 1000:
        _notification_cache.popitem(last=False)

    return (False, 0)  # Not a duplicate

app = FastAPI(title="Snappier Webhook", version="1.0")

PO_USER  = os.environ.get('PUSHOVER_USER_KEY','')
PO_TOKEN = os.environ.get('PUSHOVER_APP_TOKEN','')
EPG_CACHE = os.environ.get('EPG_CACHE','/root/SnappierServer/epg/epg_cache.json')
SCHEDULES = os.environ.get('SCHEDULES','/root/SnappierServer/schedules.json')
TITLE_PREFIX = os.environ.get('NOTIFY_TITLE_PREFIX','🎬 Snappier')


# Xtream channel cache for stream_id → epg_channel_id resolution
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'scripts'))
try:
    import xtream_cache as _xtream_cache
except ImportError:
    _xtream_cache = None

SNAPPY_API_ENABLED = os.environ.get('SNAPPY_API_ENABLED','1') in ('1','true','True','yes','YES')
SNAPPY_API_BASE    = os.environ.get('SNAPPY_API_BASE','http://127.0.0.1:8000').rstrip("/")
SNAPPY_API_KEY     = os.environ.get('SNAPPIER_API_TOKEN', os.environ.get('SNAPPY_API_TOKEN', os.environ.get('SNAPPY_API_KEY','')))
SNAPPY_API_TIMEOUT = float(os.environ.get('SNAPPY_API_TIMEOUT','5'))

# Cache limits
EPG_INDEX_MAX_SIZE = int(os.environ.get('EPG_INDEX_MAX_SIZE', '50000'))
HTTPS_CACHE_MAX_SIZE = int(os.environ.get('HTTPS_CACHE_MAX_SIZE', '1000'))

# Bounded LRU cache implementation
class BoundedDict(OrderedDict):
    """LRU cache with maximum size limit"""
    def __init__(self, max_size):
        super().__init__()
        self.max_size = max_size

    def __getitem__(self, key):
        # Move to end on access (LRU behavior)
        value = super().__getitem__(key)
        self.move_to_end(key)
        return value

    def __setitem__(self, key, value):
        if key in self:
            # Move to end (mark as recently used)
            del self[key]
        super().__setitem__(key, value)
        # Evict oldest if over limit
        while len(self) > self.max_size:
            oldest = next(iter(self))
            del self[oldest]

_https_support = BoundedDict(HTTPS_CACHE_MAX_SIZE)
_epg_cache_data = None
_epg_cache_mtime = None
_epg_index = None
_epg_channel_display = {}
_cache_stats = {'epg_hits': 0, 'epg_misses': 0, 'https_probes': 0, 'memory_warnings': 0}

_OFFSET_PATTERN = re.compile(r'^[+-]\d{4}$')

def clean_channel_name(value):
    """
    Normalize channel names that often include region codes, IDs, or suffixes.
    Mirrors the behaviour from the log monitor (bash) with a few extra guards.
    """
    if not value:
        return ""
    val = str(value).strip()
    if not val:
        return ""

    if '|' in val:
        pieces = [p.strip() for p in val.split('|') if p.strip()]
        if pieces:
            val = pieces[-1]

    val = val.replace('_', ' ')
    val = re.sub(r'\.(us|ca|uk|au|mx|tv)\b', '', val, flags=re.IGNORECASE)
    val = val.replace('/', ' / ')
    val = re.sub(r'\s+', ' ', val).strip()

    # Remove region prefixes (handle both "US " and "US:" formats)
    region_prefixes = {"US", "CA", "UK", "AU", "MX", "NZ"}
    for prefix in region_prefixes:
        # Match prefix with colon or space (e.g., "US:", "US ", "US: ")
        if val.upper().startswith(prefix):
            remainder = val[len(prefix):].lstrip(': ')
            if remainder:  # Only remove prefix if there's content after it
                val = remainder
                break

    return val.strip(' -:')

def _pick_channel_name(*values):
    for val in values:
        cleaned = clean_channel_name(val)
        if cleaned:
            return cleaned
    return ""

def _parse_timestamp(raw):
    if not raw:
        return None
    text = str(raw).strip()
    if not text:
        return None

    if text.endswith('Z'):
        try:
            return datetime.fromisoformat(text.replace('Z', '+00:00'))
        except Exception:
            pass

    sanitized = text.replace('T', '')
    base = sanitized
    offset = None
    for idx in range(8, len(sanitized)):
        ch = sanitized[idx]
        if ch in '+-':
            base = sanitized[:idx]
            offset = sanitized[idx:]
            break

    digits = re.sub(r'[^0-9]', '', base)
    if len(digits) < 6:
        return None
    if len(digits) < 14:
        digits = digits.ljust(14, '0')
    else:
        digits = digits[:14]

    try:
        dt = datetime.strptime(digits, "%Y%m%d%H%M%S")
    except ValueError:
        return None

    tz = timezone.utc
    if offset:
        offset = offset.strip().replace(':', '')  # Strip whitespace before checking pattern
        if _OFFSET_PATTERN.match(offset):
            sign = 1 if offset[0] == '+' else -1
            hours = int(offset[1:3])
            minutes = int(offset[3:5])
            delta = timedelta(hours=hours, minutes=minutes)
            if sign < 0:
                delta = -delta
            tz = timezone(delta)

    return dt.replace(tzinfo=tz)

def _normalize_start(raw):
    dt = _parse_timestamp(raw)
    if dt is None:
        return None
    try:
        return int(dt.timestamp())
    except Exception:
        return None

async def _load_epg_cache():
    global _epg_cache_data, _epg_cache_mtime, _epg_index, _epg_channel_display
    path = EPG_CACHE
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        mtime = None

    if _epg_cache_data is None or mtime != _epg_cache_mtime:
        data = await load_json(path)
        # The CLI rewrites this file in place, so for a few seconds after each
        # refresh it holds half a guide. Keep the one we have and look again on
        # the next call; with none yet, give the writer a moment.
        for _ in range(2):
            if data or _epg_cache_data or mtime is None:
                break
            await asyncio.sleep(3)
            mtime = os.path.getmtime(path) if os.path.exists(path) else None
            data = await load_json(path)
        if not data and _epg_cache_data:
            logger.warning("EPG cache unreadable, keeping the previous one", path)
            return _epg_cache_data
        _epg_cache_data = data or {}
        _epg_cache_mtime = mtime
        _epg_index = None
        _epg_channel_display = {}

    return _epg_cache_data

async def _ensure_epg_index():
    global _epg_index, _epg_channel_display, _cache_stats
    data = await _load_epg_cache()
    if _epg_index is not None:
        _cache_stats['epg_hits'] += 1
        return data, _epg_index

    _cache_stats['epg_misses'] += 1
    programmes = data.get('programmes') or []
    by_start = {}
    by_title = {}
    by_channel = {}  # channel_id (lowercase) -> list of programmes
    total_entries = 0

    for ev in programmes:
        start_key = _normalize_start(ev.get('start'))
        if start_key is not None:
            by_start.setdefault(start_key, []).append(ev)
            total_entries += 1
        title = _str(ev.get('title')).strip().lower()
        if title:
            bucket = by_title.setdefault(title, [])
            if len(bucket) < 50:
                bucket.append(ev)
                total_entries += 1
        chan = (ev.get('channel') or '').lower()
        if chan:
            by_channel.setdefault(chan, []).append(ev)

    # Enforce size limits by keeping most recent/relevant entries
    if total_entries > EPG_INDEX_MAX_SIZE:
        _cache_stats['memory_warnings'] += 1
        # Keep only recent timestamps in by_start
        if len(by_start) > EPG_INDEX_MAX_SIZE // 2:
            sorted_keys = sorted(by_start.keys(), reverse=True)[:EPG_INDEX_MAX_SIZE // 2]
            by_start = {k: by_start[k] for k in sorted_keys}

        # Keep most populated titles in by_title
        if len(by_title) > EPG_INDEX_MAX_SIZE // 2:
            sorted_titles = sorted(by_title.items(), key=lambda x: len(x[1]), reverse=True)[:EPG_INDEX_MAX_SIZE // 2]
            by_title = dict(sorted_titles)

    display = {}
    channels = data.get('channels') or {}
    for key, meta in channels.items():
        if not isinstance(meta, dict):
            continue
        chan_id = meta.get('id') or key
        disp = meta.get('displayName') or meta.get('name')
        if not disp:
            continue
        for variant in (key, chan_id, clean_channel_name(chan_id), clean_channel_name(disp)):
            if variant:
                display.setdefault(variant, disp)

    _epg_channel_display = display
    _epg_index = {'by_start': by_start, 'by_title': by_title, 'by_channel': by_channel}
    return data, _epg_index

async def load_json(path, timeout_sec=5):
    """Load JSON from file asynchronously"""
    try:
        async with aiofiles.open(path, 'r', encoding='utf-8') as f:
            content = await f.read()
            result = await asyncio.to_thread(json.loads, content)
        return result
    except FileNotFoundError:
        logger.debug(f"File not found: {path}")
        return None
    except json.JSONDecodeError as e:
        logger.warning(f"Invalid JSON in {path}", str(e))
        return None
    except Exception as e:
        logger.error(f"Failed to load {path}", str(e))
        return None

def _host_from_url(url: str):
    try:
        return urllib.parse.urlparse(url).hostname
    except Exception:
        return None

def _api_headers():
    h = {'Accept': 'application/json'}
    if SNAPPY_API_KEY:
        h['x-api-token'] = SNAPPY_API_KEY
    return h

async def api_search(title=None, channel=None, limit=10):
    if not SNAPPY_API_ENABLED:
        return None, {}
    try:
        params = {}
        if title:   params['title'] = title
        if channel: params['channel'] = channel
        if limit:   params['limit'] = str(limit)
        url = f"{SNAPPY_API_BASE}/epg/search"
        async with httpx.AsyncClient(timeout=SNAPPY_API_TIMEOUT, verify=False) as client:
            r = await client.get(url, params=params, headers=_api_headers())
            if not r.is_success:
                return None, {}
            hits = r.json()
            meta = {'total': r.headers.get('X-Total-Results'), 'returned': r.headers.get('X-Returned-Results')}
            if isinstance(hits, list) and hits:
                return hits, meta
            return None, meta
    except Exception:
        return None, {}

def _coerce_event(ev):
    if not isinstance(ev, dict): return None
    title = _str(ev.get('title')) or _str(ev.get('name')) or _str(ev.get('programTitle'))
    subtitle = _str(ev.get('subtitle')) or _str(ev.get('episodeTitle'))
    desc = _str(ev.get('desc')) or _str(ev.get('description'))
    start = ev.get('start') or ev.get('start_ts') or ev.get('startTime')
    stop = ev.get('stop') or ev.get('end') or ev.get('endTime')
    channel = ev.get('channel') or ev.get('channelName') or ev.get('ch')
    typ = ev.get('type')
    year = ev.get('year') or ev.get('releaseYear')
    return {'title': title, 'subtitle': subtitle, 'desc': desc, 'start': start, 'stop': stop, 'channel': channel, 'type': typ, 'year': year}

def _pick_best_from_list(lst, want_title=None, want_start=None):
    want = (want_title or '').strip().lower()
    want_start_key = _normalize_start(want_start)
    best = None
    best_score = -1

    for ev in lst:
        cev = _coerce_event(ev)
        if not cev:
            continue

        score = 0
        ev_title = _str(cev.get('title')).strip().lower()
        if want:
            if ev_title == want:
                score += 10
            elif want in ev_title:
                score += 4

        if want_start_key is not None:
            ev_start_key = _normalize_start(cev.get('start'))
            if ev_start_key is not None:
                diff = abs(ev_start_key - want_start_key)
                if diff <= 60:
                    score += 8
                elif diff <= 300:
                    score += 5
                elif diff <= 900:
                    score += 3

        if score == 0 and best is not None:
            continue

        if score > best_score:
            best_score = score
            best = cev

    if best is None and lst:
        for ev in lst:
            cev = _coerce_event(ev)
            if cev:
                return cev
    return best

async def api_find_program(channel=None, title=None, start=None):
    hits, meta = (None, {})
    if title and channel:
        hits, meta = await api_search(title=title, channel=channel, limit=10)
        if hits: return _pick_best_from_list(hits, title, start), meta
    if title:
        hits, meta = await api_search(title=title, limit=10)
        if hits: return _pick_best_from_list(hits, title, start), meta
    if channel:
        hits, meta = await api_search(channel=channel, limit=10)
        if hits: return _pick_best_from_list(hits, want_start=start), meta
    return None, meta

def _parse_airtime_digits(airtime_str):
    """Extract raw date-time digits from timeshift URL air time (YYYY-MM-DD:HH-MM).

    Returns 12-digit string like '202603252000' (YYYYMMDDHHmm) or None.

    IMPORTANT: The timeshift URL encodes air time in the PROVIDER's server
    timezone (Xtream server_info.timezone, e.g. Europe/London for Beta and
    Gamma, UTC for Alpha). Prefer _airtime_epoch() when that timezone is
    known; raw digits are only a fallback and collide whenever the provider's
    timezone differs from the EPG entry's offset.
    """
    if not airtime_str:
        return None
    m = re.match(r'^(\d{4})-(\d{2})-(\d{2}):(\d{2})-(\d{2})$', airtime_str)
    if not m:
        return None
    return f"{m.group(1)}{m.group(2)}{m.group(3)}{m.group(4)}{m.group(5)}"


def _airtime_epoch(airtime_str, tz_name):
    """Convert a timeshift airtime (YYYY-MM-DD:HH-MM) to a UTC epoch using the
    provider's IANA timezone. Returns None if either is missing/invalid."""
    digits = _parse_airtime_digits(airtime_str)
    if not digits or not tz_name:
        return None
    try:
        from zoneinfo import ZoneInfo
        dt = datetime.strptime(digits, "%Y%m%d%H%M").replace(tzinfo=ZoneInfo(tz_name))
        return int(dt.timestamp())
    except Exception:
        return None


def _epg_start_digits(raw_start):
    """Extract raw date-time digits (YYYYMMDDHHmm) from an EPG start string.
    Handles '20260325200000 -0400' and '20260325200000 +0000' formats.
    Returns 12-digit string like '202603252000' or None."""
    if not raw_start or not isinstance(raw_start, str):
        return None
    m = re.match(r'^(\d{12})', raw_start.strip())
    return m.group(1) if m else None


async def cache_find_catchup(title, airtime=None, download_ts=None, epg_channel_id=None, provider_source=None, provider_tz=None):
    """Deterministic EPG lookup for recordings.

    Requires *epg_channel_id* (resolved from Xtream API via stream_id). When
    *airtime* is given (catch-up timeshift URL), matches the channel programme
    whose start digits equal the airtime digits. Else, if *download_ts* is
    given, picks the programme currently airing at that timestamp.
    *provider_tz* (the provider's server_info.timezone) turns the airtime into
    an exact instant; without it we fall back to comparing raw digits.
    *provider_source* (e.g. "Beta") prefers same-source entries when a channel
    has multiple EPG sources.
    """
    if not epg_channel_id:
        return None

    data, index = await _ensure_epg_index()
    if not data:
        return None

    air_digits = _parse_airtime_digits(airtime)
    air_epoch = _airtime_epoch(airtime, provider_tz)
    dl_epoch = _normalize_start(download_ts) if download_ts else None
    if not air_digits and dl_epoch is None:
        return None

    by_channel = index.get('by_channel', {})

    # Deterministic match: only programmes for the resolved channel. No title
    # fuzzy-matching, no cross-channel fallback.
    candidates = by_channel.get(epg_channel_id.lower(), [])
    candidate_sets = [candidates] if candidates else []

    best = None
    method = None
    for candidates in candidate_sets:
        best_start = None
        best_priority = 999

        # Phase 0 (airtime converted with the provider's timezone) — exact
        # instant, so immune to EPG sources using a different offset.
        if air_epoch is not None:
            best_key = None
            for ev in candidates:
                ev_start = _normalize_start(ev.get('start'))
                if ev_start is None or abs(ev_start - air_epoch) > 120:
                    continue
                ev_priority = ev.get('priority', 999)
                if not isinstance(ev_priority, int):
                    ev_priority = 999
                key = (not (provider_source and ev.get('source', '') == provider_source),
                       ev_priority, abs(ev_start - air_epoch))
                if best_key is None or key < best_key:
                    best, best_key = ev, key
            if best:
                method = "channel+airtime_tz"
            else:
                # No programme starts at the airtime (off-boundary request):
                # take the one airing at that instant. Never fall through to
                # digits here — with a known tz they're exactly the bug.
                for ev in candidates:
                    ev_start = _normalize_start(ev.get('start'))
                    ev_stop = _normalize_start(ev.get('stop'))
                    if ev_start is None or ev_start > air_epoch:
                        continue
                    if ev_stop is not None and ev_stop <= air_epoch:
                        continue
                    if best is None or ev_start > best_start:
                        best, best_start = ev, ev_start
                if best:
                    method = "channel+airtime_tz(airing)"
            if best:
                best_start = _normalize_start(best.get('start'))
                best_priority = best.get('priority', 999)

        # Phase 1 (digit matching from timeshift URL airtime) — primary strategy.
        # When provider_source is known, prefer entries from that source to
        # avoid digit collisions between different-timezone EPG sources
        # (e.g. Alpha -0400 vs Beta +0000 both having digits '202603252000').
        if best is None and air_digits is not None and air_epoch is None:
            source_match = None   # best match from same source as provider
            source_match_pri = 999
            any_match = None      # best match from any source (fallback)
            any_match_pri = 999
            for ev in candidates:
                ev_digits = _epg_start_digits(ev.get('start'))
                if not ev_digits or ev_digits != air_digits:
                    continue
                ev_priority = ev.get('priority', 999)
                if not isinstance(ev_priority, int):
                    ev_priority = 999
                ev_source = ev.get('source', '')
                # Same-source match takes absolute priority
                if provider_source and ev_source == provider_source:
                    if source_match is None or ev_priority < source_match_pri:
                        source_match = ev
                        source_match_pri = ev_priority
                # Track best from any source as fallback
                if any_match is None or ev_priority < any_match_pri:
                    any_match = ev
                    any_match_pri = ev_priority
            best = source_match or any_match
            if best:
                method = "channel+digits"
                best_start = _normalize_start(best.get('start'))
                best_priority = best.get('priority', 999)

        # Phase 2: most recent start before download time (last resort)
        if best is None and dl_epoch is not None:
            for ev in candidates:
                ev_priority = ev.get('priority', 999)
                if not isinstance(ev_priority, int):
                    ev_priority = 999
                ev_start = _normalize_start(ev.get('start'))
                if ev_start is None:
                    continue
                if ev_start > dl_epoch:
                    continue
                if (best_start is None
                        or ev_start > best_start
                        or (ev_start == best_start and ev_priority < best_priority)):
                    best = ev
                    best_start = ev_start
                    best_priority = ev_priority
                    method = "channel+download_ts"

        if best:
            break

    if not best:
        method = "channel+digits" if air_digits else "channel+download_ts"
        logger.debug(f"EPG lookup ({method}): no match",
                     f"channel={epg_channel_id}, ref={airtime or download_ts}")
        return None

    meta = dict(best)
    chan_key = meta.get('channel')
    display = None
    if chan_key:
        display = _epg_channel_display.get(chan_key)
        if not display:
            display = _epg_channel_display.get(clean_channel_name(chan_key))
    if display:
        meta.setdefault('channelName', display)
    if chan_key:
        meta.setdefault('channelClean', clean_channel_name(chan_key))

    logger.debug(f"Catchup EPG lookup ({method}): matched",
                 f"channel={chan_key}, name={display}, "
                 f"title={_str(best.get('title'))}, "
                 f"start={best.get('start')}, stop={best.get('stop')}")
    return meta


def _format_meta_timestamp(raw):
    """Convert an EPG-style timestamp to 'YYYYMMDDHHMMSS +0000' UTC, matching
    the format metadata_fixer.py writes for catch-up .meta.json sidecars."""
    dt = _parse_timestamp(raw)
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).strftime("%Y%m%d%H%M%S") + " +0000"


def _write_recording_meta_json(filepath, channel_name, program_name, meta, epg_data, description, provider_name):
    """Write a .meta.json sidecar for a completed scheduled/live recording.

    metadata_fixer.py only ever enriches catch-up-style recordings
    (--Program--TIMESTAMP--UUID); scheduled/live recordings
    (Channel--Program--START--END--UUID) never get a sidecar from anywhere
    else, so the CLI's /recordings API returns blank channel_name/
    programme_name/description for them and the dashboard shows
    "Uncategorized"/placeholder titles. We already resolve the matching EPG
    programme here to build the Pushover notification, so persist it too.
    """
    try:
        rec_dir = os.path.dirname(filepath)
        meta_dir = os.path.join(rec_dir, "metaData")
        meta_path = os.path.join(meta_dir, os.path.basename(filepath) + ".meta.json")
        if os.path.exists(meta_path):
            return  # don't clobber an existing sidecar (e.g. a manual fix)

        if not meta:
            # No EPG match we trust: carry the CLI's own sidecar (written from
            # the client's request) over to the remuxed file instead.
            upstream = _read_upstream_sidecar(filepath)
            if not upstream:
                return
            sidecar = {k: upstream.get(k) or "" for k in
                       ("channel_name", "programme_name", "start_time", "end_time", "logo")}
            # Our cleaned names over the CLI's raw ones ("US: …", "… ᴸᶦᵛᵉ").
            if channel_name and channel_name != "Unknown":
                sidecar["channel_name"] = channel_name
            if program_name and program_name != "Unknown":
                sidecar["programme_name"] = program_name
            if upstream.get("playlistName") or provider_name:
                sidecar["playlistName"] = upstream.get("playlistName") or provider_name
            sidecar["description"] = (description if isinstance(description, str) and description
                                      else upstream.get("description") or "")
            os.makedirs(meta_dir, exist_ok=True)
            tmp_path = meta_path + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(sidecar, f, ensure_ascii=False)
            os.replace(tmp_path, meta_path)
            logger.info("Wrote recording .meta.json from CLI sidecar", meta_path)
            return

        chan_key = (meta or {}).get('channel') or ""
        channels = (epg_data or {}).get('channels') or {}
        ch_meta = channels.get(chan_key) or {}
        logo = ch_meta.get('icon') or ""
        if isinstance(logo, list):
            logo = logo[0] if logo else ""

        raw_desc = description or (meta or {}).get('desc') or (meta or {}).get('description') or ""
        if isinstance(raw_desc, dict):
            raw_desc = raw_desc.get('_') or raw_desc.get('text') or ""

        sidecar = {
            "channel_name": channel_name or "",
            "programme_name": program_name or "",
            "start_time": _format_meta_timestamp((meta or {}).get('start')) or "",
            "end_time": _format_meta_timestamp((meta or {}).get('stop')) or "",
            "logo": logo,
        }
        if provider_name:
            sidecar["playlistName"] = provider_name
        sidecar["description"] = raw_desc if isinstance(raw_desc, str) else ""

        os.makedirs(meta_dir, exist_ok=True)
        tmp_path = meta_path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(sidecar, f, ensure_ascii=False)
        os.replace(tmp_path, meta_path)
        logger.info("Wrote recording .meta.json", meta_path)
    except Exception as e:
        logger.warning("Failed to write recording .meta.json", f"{filepath}: {e}")


RECORDINGS_DIR = os.environ.get('RECORDINGS_DIR', '/root/SnappierServer/Recordings')


def _read_recording_sidecar(file_ref):
    """Return the metaData/<file>.meta.json sidecar for a recording, or None.

    Comskip runs after the recording's sidecar has been written, and since CLI
    2.0.7 ffmpeg reads from a local relay so there is no provider stream_id to
    look the programme up by. The sidecar is the same recording's own record.
    The remuxed .mkv's sidecar wins; the pre-remux .ts one is the fallback.
    """
    if not file_ref:
        return None
    rec_dir = os.path.dirname(file_ref) or RECORDINGS_DIR
    base = os.path.basename(file_ref)
    names = [base]
    if base.endswith('.mkv'):
        names.append(base[:-4] + '.ts')
    for name in names:
        path = os.path.join(rec_dir, 'metaData', name + '.meta.json')
        try:
            with open(path, encoding='utf-8') as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and isinstance(data.get('description'), str) and data['description'].strip():
            return data
    return None


def _read_upstream_sidecar(file_ref):
    """The CLI's own sidecar for a recording, written from the client's request
    at download start: metaData/<stem>.ts.meta.json. Unlike ours (.mkv), it
    holds the provider's exact channel name and the programme's real times."""
    if not file_ref:
        return None
    rec_dir = os.path.dirname(file_ref) or RECORDINGS_DIR
    stem = re.sub(r'\.(ts|mkv|mp4|m4v)$', '', os.path.basename(file_ref), flags=re.IGNORECASE)
    try:
        with open(os.path.join(rec_dir, 'metaData', stem + '.ts.meta.json'), encoding='utf-8') as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


_REC_NAME_RE = re.compile(
    r'^(?P<chan>[^/]+?)--.*?--(?P<start>\d{8}T\d{6}[+-]\d{4})'
    r'(?:--(?P<end>\d{8}T\d{6}[+-]\d{4}))?--[0-9a-fA-F]{8}-[0-9a-fA-F-]{27}'
)


def _recording_window(file_ref):
    """(channel_segment, start_epoch, end_epoch) for Channel--Program--START--END--UUID.

    The CLI names live/scheduled recordings and (since well before 2.0.7)
    catch-ups this way, with START/END the programme's own times, offset
    included. Old-style catch-ups (--Program--DOWNLOAD_TS--UUID) have no
    channel and a download time instead, so they return (None, None, None).
    """
    m = _REC_NAME_RE.match(os.path.basename(file_ref or ''))
    if not m:
        return None, None, None
    return m.group('chan'), _normalize_start(m.group('start')), _normalize_start(m.group('end'))


def _overlaps_window(ev_start, ev_stop, w_start, w_end):
    """False only when the programme provably airs outside [w_start, w_end)."""
    if ev_start is None or w_start is None:
        return True
    if w_end is not None and ev_start >= w_end:
        return False
    if ev_stop is not None and ev_stop <= w_start:
        return False
    return True


def _title_key(value):
    return re.sub(r'[^a-z0-9]', '', _str(value).lower())


async def _resolve_channel_by_name(names, title, w_start, w_end, playlist=None):
    """Identify the provider stream from the recording's channel name.

    Returns (provider_domain, stream_id, epg_channel_id) or None. A name that
    several EPG channels share (e.g. a US and a CA feed) is only accepted when
    exactly one of them airs *title* inside the recording window, or when the
    ones that do are each a different provider's ID for it. *playlist* (the CLI
    sidecar's playlistName) narrows the search to the provider recorded from.
    When several providers carry the channel, provider_domain and stream_id
    are None: the channel is known, which provider recorded it is not.
    """
    if not _xtream_cache or not hasattr(_xtream_cache, 'lookup_by_name'):
        return None
    for name in names:
        if not name:
            continue
        hits = [h for h in await asyncio.to_thread(_xtream_cache.lookup_by_name, name, playlist) if h[2]]
        by_epg = {}
        for h in hits:
            by_epg.setdefault(h[2].lower(), []).append(h)

        def pick(epg_hits):
            if len({d for d, _, _ in epg_hits}) > 1:
                return None, None, epg_hits[0][2]
            return epg_hits[0]

        if len(by_epg) == 1:
            return pick(next(iter(by_epg.values())))
        if not by_epg:
            continue
        _, index = await _ensure_epg_index()
        by_channel = (index or {}).get('by_channel', {})
        want = _title_key(title)
        survivors = [
            epg_hits for epg_id, epg_hits in by_epg.items()
            if want and any(
                _title_key(ev.get('title')) == want
                and _overlaps_window(_normalize_start(ev.get('start')), _normalize_start(ev.get('stop')), w_start, w_end)
                for ev in by_channel.get(epg_id, [])
            )
        ]
        if len(survivors) == 1:
            return pick(survivors[0])
        domains = [{d for d, _, _ in epg_hits} for epg_hits in survivors]
        if survivors and sum(map(len, domains)) == len(set().union(*domains)):
            # No provider has two of them, so this is one channel under each
            # provider's own ID. Take the first configured provider's.
            return None, None, survivors[0][0][2]
        logger.debug("Channel name ambiguous", f"name={name}, epg_ids={sorted(by_epg)}, airing_title={len(survivors)}")
    return None


async def cache_find_program(channel=None, title=None, start_ts=None, prefer_past=False):
    data, index = await _ensure_epg_index()
    if not data:
        return None

    start_key = _normalize_start(start_ts)
    # Normalize title by removing punctuation for better matching
    title_key = (title or '').strip().lower()
    title_key_norm = re.sub(r'[^\w\s]', '', title_key).strip()  # Remove punctuation
    channel_clean = clean_channel_name(channel)

    candidates = []
    seen = set()

    # For catch-ups, prioritize title search over timestamp search
    # since catch-ups can be requested hours after the original airing
    if prefer_past and title_key_norm:
        # Search all programs and match with normalized title comparison
        # (can't rely on index since payload may not have punctuation like "gutfeld" vs "gutfeld!")
        for ev in data.get('programmes', []):
            ev_title = _str(ev.get('title')).strip().lower()
            ev_title_norm = re.sub(r'[^\w\s]', '', ev_title).strip()

            # Match if normalized titles are equal or very similar
            if ev_title_norm == title_key_norm or title_key_norm in ev_title_norm:
                marker = id(ev)
                if marker in seen:
                    continue
                candidates.append(ev)
                seen.add(marker)
                # Limit to 100 candidates for performance
                if len(candidates) >= 100:
                    break
    elif start_key is not None:
        # For live recordings, search by timestamp with narrow window
        for delta in (0, -60, 60, -120, 120):
            bucket = index['by_start'].get(start_key + delta)
            if not bucket:
                continue
            for ev in bucket:
                marker = id(ev)
                if marker in seen:
                    continue
                candidates.append(ev)
                seen.add(marker)

    if title_key and not prefer_past:
        # Search by exact lowercase title
        for ev in index['by_title'].get(title_key, []):
            marker = id(ev)
            if marker in seen:
                continue
            candidates.append(ev)
            seen.add(marker)

        # Also search by normalized title (without punctuation)
        if title_key_norm and title_key_norm != title_key:
            for ev in index['by_title'].get(title_key_norm, []):
                marker = id(ev)
                if marker in seen:
                    continue
                candidates.append(ev)
                seen.add(marker)

    if not candidates and title_key:
        for ev in data.get('programmes', []):
            ev_title = _str(ev.get('title')).strip().lower()
            ev_title_norm = re.sub(r'[^\w\s]', '', ev_title).strip()
            if ev_title == title_key or ev_title_norm == title_key_norm:
                candidates.append(ev)
                if len(candidates) >= 10:  # Limit fallback search
                    break

    if not candidates and channel_clean:
        for ev in data.get('programmes', []):
            ev_chan_clean = clean_channel_name(ev.get('channel'))
            if ev_chan_clean and ev_chan_clean.lower() == channel_clean.lower():
                candidates.append(ev)
                break

    best = None
    best_score = -1
    debug_scores = []
    for ev in candidates:
        score = 0
        score_breakdown = {}
        ev_title = _str(ev.get('title')).strip().lower()
        ev_title_norm = re.sub(r'[^\w\s]', '', ev_title).strip()  # Normalize for comparison
        if title_key and ev_title:
            # Compare normalized titles (without punctuation)
            if ev_title_norm == title_key_norm:
                score += 6
                score_breakdown['title_exact'] = 6
            elif title_key_norm in ev_title_norm or ev_title_norm in title_key_norm:
                score += 4
                score_breakdown['title_normalized_match'] = 4
            elif title_key in ev_title:
                score += 3
                score_breakdown['title_partial'] = 3

        if start_key is not None:
            ev_start_key = _normalize_start(ev.get('start'))
            if ev_start_key is not None:
                diff = abs(ev_start_key - start_key)
                time_offset = ev_start_key - start_key  # Positive = future, Negative = past

                if diff == 0:
                    score += 20  # Exact match is very strong signal
                    score_breakdown['time_exact'] = 20
                elif diff <= 60:
                    score += 10
                    score_breakdown['time_1min'] = 10
                elif diff <= 180:
                    score += 5
                    score_breakdown['time_3min'] = 5
                elif diff <= 600:
                    score += 2
                    score_breakdown['time_10min'] = 2

                # For catch-ups only: prefer entries that aired in the PAST
                # Catch-ups are always for content that already aired, not upcoming shows
                if prefer_past:
                    # Apply distance-based scoring: prefer airings closest to payload time
                    # This is important for daily shows (e.g., Gutfeld) to select right episode
                    if diff <= 86400:  # Within 24 hours is reasonable
                        # Closer to payload = higher score
                        # Linear decay: 24h diff = 3 points, 0h diff covered by exact/close matches above
                        hours_diff = diff / 3600
                        distance_bonus = max(0, 3 - (hours_diff / 8))  # Decreases from 3 to 0 over 24 hours
                        score += distance_bonus
                        score_breakdown['distance_bonus'] = round(distance_bonus, 1)

                    if time_offset < -3600:  # More than 1 hour in the past
                        # This aired well in the past, give bonus
                        score += 5
                        score_breakdown['past_bonus'] = 5
                    elif time_offset > 3600:  # More than 1 hour in the future
                        # This is upcoming/future content, heavily penalize for catch-ups
                        score -= 15
                        score_breakdown['future_penalty'] = -15

        if channel_clean:
            ev_chan_clean = clean_channel_name(ev.get('channel'))
            if ev_chan_clean:
                if ev_chan_clean.lower() == channel_clean.lower():
                    score += 4
                    score_breakdown['channel_exact'] = 4
                elif channel_clean.lower() in ev_chan_clean.lower():
                    score += 2
                    score_breakdown['channel_partial'] = 2

        # Prefer major US networks over specialty channels
        ev_channel = (ev.get('channel') or '').upper()
        if 'FOXNEWS' in ev_channel or 'FOX NEWS' in ev_channel:
            score += 5  # Strong preference for Fox News
            score_breakdown['network_foxnews'] = 5
        elif 'NBC' in ev_channel or 'CBS' in ev_channel or 'ABC' in ev_channel or 'FOX' in ev_channel:
            score += 3  # Preference for major broadcast networks
            score_breakdown['network_major'] = 3
        elif 'AMC' in ev_channel or 'TNT' in ev_channel or 'USA' in ev_channel or 'TBS' in ev_channel or 'BRAVO' in ev_channel or 'FX' in ev_channel or 'HULU' in ev_channel:
            score += 4  # Preference for major cable networks
            score_breakdown['network_cable'] = 4
        elif 'AFN' in ev_channel or 'MILITARY' in ev_channel:
            score -= 10  # Strongly deprioritize military/specialty channels
            score_breakdown['network_afn_penalty'] = -10

        priority = ev.get('priority')
        if isinstance(priority, int):
            bonus = max(0, min(priority, 3))
            score += bonus
            score_breakdown['priority'] = bonus

        debug_scores.append({
            'channel': ev.get('channel'),
            'title': _str(ev.get('title')),
            'score': score,
            'breakdown': score_breakdown
        })

        # Update best if score is higher, OR if score is tied but this entry aired earlier
        # (for catch-ups, earlier airings are more likely to be originals vs reruns)
        should_update = False
        if score > best_score:
            should_update = True
        elif score == best_score and best is not None and prefer_past:
            # Tie-breaker: prefer earlier airing for catch-ups
            ev_start_key = _normalize_start(ev.get('start'))
            best_start_key = _normalize_start(best.get('start'))
            if ev_start_key is not None and best_start_key is not None:
                if ev_start_key < best_start_key:  # Earlier = smaller timestamp
                    should_update = True
                    score_breakdown['earlier_tiebreaker'] = 'preferred'

        if should_update:
            best_score = score
            best = ev
            if score >= 12:
                break

    # Log top 3 candidates for debugging
    if debug_scores:
        sorted_scores = sorted(debug_scores, key=lambda x: x['score'], reverse=True)[:3]
        logger.debug(f"Top 3 EPG matches for '{title_key}'")
        for i, entry in enumerate(sorted_scores):
            breakdown_str = ", ".join([f"{k}={v}" for k, v in entry['breakdown'].items()])
            logger.debug(f"  Match {i+1}: {entry['channel']} - {entry['title']}", f"score={entry['score']} [{breakdown_str}]")

    if not best:
        if candidates:
            best = candidates[0]
        else:
            return None

    meta = dict(best)
    chan_key = meta.get('channel')
    display = None
    if chan_key:
        display = _epg_channel_display.get(chan_key)
        if not display:
            display = _epg_channel_display.get(clean_channel_name(chan_key))
    if display:
        meta.setdefault('channelName', display)
    if chan_key:
        meta.setdefault('channelClean', clean_channel_name(chan_key))
    return meta

# Messages Pushover could not take yet, oldest first. Our only way out is the
# VPN tunnel, so the failure most worth reporting is the one whose alert is
# likely to fail too. One task sends them in order; while any are waiting, new
# ones join the line, so a resumed cannot overtake its interrupted.
# In memory: lost if the container is recreated meanwhile.
_undelivered = deque()
_redelivery_task = None
REDELIVERY_DELAYS = [5, 15, 30, 60, 120]   # seconds; the last one repeats
REDELIVERY_MAX_AGE = 2 * 3600
REDELIVERY_MAX = 50


def _worth_retrying(res):
    """True for outages (network, 429, 5xx); False for sent or rejected."""
    if not isinstance(res, dict):
        return True
    status = res.get('status')
    if status == 1 or res.get('error') == 'Pushover not configured':
        return False
    return status is None or status == 429 or (isinstance(status, int) and status >= 500)


async def _redeliver():
    failures = 0
    while _undelivered:
        await asyncio.sleep(REDELIVERY_DELAYS[min(failures, len(REDELIVERY_DELAYS) - 1)])
        while _undelivered:
            title, message, priority, since = _undelivered[0]
            when = datetime.fromtimestamp(since).astimezone().strftime("%Y-%m-%d %I:%M:%S %p %Z")
            res = await pushover_send(title=title, message=f"{message}\n\n🕓 Delayed: this happened at {when}", priority=priority)
            if _worth_retrying(res) and time.time() - since < REDELIVERY_MAX_AGE:
                failures += 1
                break
            _undelivered.popleft()
            if isinstance(res, dict) and res.get('status') == 1:
                failures = 0
                logger.info("Delayed notification delivered", title)
            else:
                logger.error("Delayed notification given up", f"{title}: {res}")


def _queue_redelivery(title, message, priority):
    global _redelivery_task
    if len(_undelivered) >= REDELIVERY_MAX:
        logger.error("Redelivery queue full, notification dropped", title)
        return False
    _undelivered.append((title, message, priority, time.time()))
    if _redelivery_task is None or _redelivery_task.done():
        _redelivery_task = asyncio.create_task(_redeliver())
    logger.warning("Pushover unreachable, will keep trying", title)
    return True


async def deliver(title, message, priority=0):
    """Send now, or queue. One attempt only: log_monitor waits for our answer,
    and with the VPN down each attempt hangs until its timeout."""
    if _undelivered:
        return {'ok': False, 'error': 'earlier messages are waiting'}, _queue_redelivery(title, message, priority)
    res = await pushover_send(title=title, message=message, priority=priority)
    return res, _worth_retrying(res) and _queue_redelivery(title, message, priority)


async def pushover_send(title, message, priority=0):
    """One attempt. Returns Pushover's answer, or {'ok': False, ...}."""
    if not (PO_USER and PO_TOKEN):
        logger.error("Pushover not configured", f"PO_USER={'*' * 8 if PO_USER else 'missing'} PO_TOKEN={'*' * 8 if PO_TOKEN else 'missing'}")
        return {'ok': False, 'error': 'Pushover not configured'}
    data = {'token': PO_TOKEN, 'user': PO_USER, 'title': title, 'message': message, 'priority': priority}
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await asyncio.wait_for(client.post('https://api.pushover.net/1/messages.json', data=data), 15)
        if r.status_code == 200 and r.json().get('status') == 1:
            return r.json()
        logger.warning("Pushover request failed", f"status={r.status_code}")
        return {'ok': False, 'status': r.status_code}
    except (httpx.RequestError, asyncio.TimeoutError, ValueError) as e:
        logger.warning("Pushover request failed", type(e).__name__)
        return {'ok': False, 'error': type(e).__name__}

_ACTION_MAP = {
    # canonical actions
    "catchup_started":      {"title": "📥 Catch-Up Download Started", "priority": 0},
    "catchup_completed":    {"title": "✅ Catch-Up Download Complete", "priority": 0},
    "catchup_failed":       {"title": "❗ Catch-Up Download Failed",   "priority": 1},
    "catchup_exit":         {"title": "⏹️ Catch-Up Download Exited",  "priority": 0},

    "movie_started":        {"title": "🎬 Movie Download Started",     "priority": 0},
    "movie_completed":      {"title": "✅ Movie Download Complete",   "priority": 0},
    "movie_failed":         {"title": "❗ Movie Download Failed",      "priority": 1},
    "movie_exit":           {"title": "⏹️ Movie Download Exited",      "priority": 0},

    "series_started":       {"title": "🎞️ Series Download Started",   "priority": 0},
    "series_completed":     {"title": "✅ Series Download Complete",  "priority": 0},
    "series_failed":        {"title": "❗ Series Download Failed",     "priority": 1},
    "series_exit":          {"title": "⏹️ Series Download Exited",     "priority": 0},

    "recording_scheduled":  {"title": "🗓️ Recording Scheduled",        "priority": 0},
    "recording_started":    {"title": "🔴 Recording Started",          "priority": 0},
    "recording_live_started": {"title": "🔴 Recording Started",        "priority": 0},
    "recording_completed":  {"title": "✅ Recording Complete",         "priority": 0},
    "recording_failed":     {"title": "❗ Recording Failed",           "priority": 1},
    "recording_interrupted": {"title": "⚠️ Recording Interrupted",     "priority": 1},
    "recording_resumed":    {"title": "▶️ Recording Resumed",          "priority": 0},
    "recording_cancelled":  {"title": "❌ Recording Cancelled",         "priority": 0},

    "comskip_completed":    {"title": "✂️ Commercial Detection Complete", "priority": 0},
    "comskip_failed":       {"title": "❗ Commercial Detection Failed",    "priority": 1},

    "health_warn":          {"title": "❗ Health Warning",             "priority": 1},
    "server_error":         {"title": "❗ Server Error",               "priority": 1},
    "server_failed":        {"title": "❗ Server Failure",             "priority": 1},
    "epg_match":            {"title": "📇 EPG Match",                  "priority": -2},
    "ffmpeg_retry":         {"title": "🔁 Stream Reconnected/Upgraded","priority": -1},

    # extra events emitted by the log monitor (low priority/noise)
    "remux_started":        {"title": "🧩 Remux Started",              "priority": -2},
    "remux_finished":       {"title": "✅ Remux Finished",             "priority": -2},
    "download_started":     {"title": "📥 Download Started",           "priority": -2},
    "cleanup_deleted_ts":   {"title": "🧹 Cleanup: TS Deleted",        "priority": -2},

    # synonyms for older emitters
    "catchup_finished":     {"title": "✅ Catch-Up Download Complete", "priority": 0},
}

def safe_trim(s: str, limit: int) -> str:
    s = (s or "").strip()
    return (s[:limit] + "…") if len(s) > limit else s

def _as_int(x, default=None):
    try: return int(x)
    except: return default

FFPROBE_BIN = os.environ.get("NOTIFY_FFPROBE", "/usr/local/bin/ffprobe")

def _probe_duration_min(path):
    """Actual media duration of `path` in whole minutes, or None.

    Blocking — call via asyncio.to_thread.  Used for *_completed notifications
    because the schedule/EPG window only describes what was *requested*: it
    misses the ffmpeg-wrapper's catch-up buffer (CATCHUP_BUFFER_MINUTES) and
    live-recording padding, so start/end arithmetic under-reports the file.
    """
    if not path:
        return None
    if not os.path.isfile(path):
        return None
    try:
        proc = subprocess.run(
            [FFPROBE_BIN, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", path],
            capture_output=True, text=True, timeout=15,
        )
        if proc.returncode != 0:
            return None
        secs = float((proc.stdout or "").strip())
    except Exception:
        return None
    return int(round(secs / 60)) if secs > 0 else None

@app.post('/notify')
async def notify(request: Request):
    request.state.dedup_key = None
    try:
        return await _handle_notify(request)
    except Exception:
        # The caller gets a 500 and tries again; that retry is no duplicate.
        _notification_cache.pop(request.state.dedup_key, None)
        raise


async def _handle_notify(request: Request):
    payload = None
    try:
        # Read body once - it can't be re-read in FastAPI
        body = await request.body()
        if body:
            body_str = body.decode('utf-8', errors='replace')
            try:
                payload = json.loads(body_str)
            except json.JSONDecodeError:
                # If JSON parsing fails, treat as raw text
                payload = {'text': body_str}
        else:
            payload = {}
    except Exception as e:
        logger.error("Failed to parse request body", str(e))
        payload = {'text': ''}

    # Preserve empty strings instead of converting to None via 'or' operator
    # This is important for catchups where channel may legitimately be empty
    channel_hint = payload.get('channel') if payload and 'channel' in payload else payload.get('ch') if payload else None
    channel_clean = clean_channel_name(channel_hint)
    if not channel_clean:
        channel_clean = None
    title   = (payload or {}).get('title')   or (payload or {}).get('program')
    start   = (payload or {}).get('start')   or (payload or {}).get('ts')
    start_local = (payload or {}).get('start_local') or (payload or {}).get('start_local_formatted')
    end     = (payload or {}).get('end')     or (payload or {}).get('end_time')
    end_local = (payload or {}).get('end_local') or (payload or {}).get('end_local_formatted')
    airtime = (payload or {}).get('airtime')  # from timeshift URL, format: YYYY-MM-DD:HH-MM

    # Extract action early so we can use it for EPG lookup logic
    action = (payload or {}).get('action', '').strip().lower()

    # Validate that action is present and non-empty
    if not action:
        error_msg = "Missing or empty 'action' field in webhook payload"
        logger.error(error_msg, f"payload={json.dumps(payload, default=str)[:300]}")
        return JSONResponse({"ok": False, "error": error_msg}, status_code=400)

    # Extract job_id and file for deduplication check
    job_id_full = (payload or {}).get("job_id_full") or (payload or {}).get("job_id") or ""
    file_path = (payload or {}).get("file") or ""

    # Check for duplicate notifications within TTL window
    is_duplicate, elapsed = _check_and_record_notification(action, job_id_full, file_path)
    if is_duplicate:
        logger.warning(
            f"Duplicate notification suppressed",
            f"action={action}, job={job_id_full[:8] if job_id_full else 'unknown'}..., elapsed={elapsed:.1f}s"
        )
        return JSONResponse({
            "ok": True,
            "deduplicated": True,
            "elapsed_since_last": f"{elapsed:.1f}s",
            "action": action
        })
    request.state.dedup_key = _notification_key(action, job_id_full, file_path)

    meta = None
    used_api = False

    # Determine if this is a catch-up (will need prefer_past=True)
    is_catchup = action.startswith('catchup_') if action else False

    # Normalize title for catch-ups: replace " s " with "'s " (e.g., "Freddy s Revenge" -> "Freddy's Revenge")
    # This fixes titles parsed from filenames where underscores replaced apostrophes
    if is_catchup and title:
        title = re.sub(r' s\b', "'s", title, flags=re.IGNORECASE)

    # Debug logging for catchups with empty channel
    if is_catchup and not channel_hint:
        logger.debug("Catchup event with empty channel", f"action={action}, title={title}, start={start}")

    # EPG lookup
    # Resolve stream_id → epg_channel_id via Xtream API cache (all recording types)
    provider_domain = (payload or {}).get('provider_domain')
    stream_id = (payload or {}).get('stream_id')
    epg_channel_id = None
    provider_channel_name = None
    provider_source_name = None
    provider_tz = None
    if _xtream_cache and provider_domain and stream_id:
        # Run in thread to avoid blocking the event loop during cache refresh (~7s)
        epg_channel_id = await asyncio.to_thread(_xtream_cache.lookup, provider_domain, stream_id)
        # Get the provider-specific channel name (e.g. "Bravo East" from Alpha)
        raw_name = await asyncio.to_thread(_xtream_cache.lookup_name, provider_domain, stream_id)
        if raw_name:
            provider_channel_name = re.sub(r'^[A-Z]{2,3}\s*:\s*', '', raw_name).strip() or raw_name
        # Get the EPG source name (e.g. "Alpha") to prefer same-source EPG entries
        provider_source_name = await asyncio.to_thread(_xtream_cache.lookup_provider_name, provider_domain)
        provider_tz = await asyncio.to_thread(_xtream_cache.lookup_timezone, provider_domain)
        if epg_channel_id:
            logger.debug("Xtream channel resolved",
                         f"provider={provider_domain}, stream_id={stream_id}, epg_channel={epg_channel_id}, provider_name={provider_channel_name}, source={provider_source_name}, tz={provider_tz}")

    # Since CLI 2.0.7 ffmpeg reads from a local relay, so the payload never
    # carries provider_domain/stream_id. Identify the stream by the channel
    # name the recording was made under instead, and keep its own air window
    # (from the filename) as the check on whatever the lookups below return.
    rec_file = (payload or {}).get('file')
    rec_chan, rec_start, rec_end = _recording_window(rec_file)
    if not epg_channel_id and _xtream_cache and rec_start is not None:
        upstream = await asyncio.to_thread(_read_upstream_sidecar, rec_file) or {}
        hit = await _resolve_channel_by_name(
            [_str(upstream.get('channel_name')), rec_chan], title, rec_start, rec_end,
            _str(upstream.get('playlistName')))
        if hit:
            provider_domain, stream_id, epg_channel_id = hit
            if provider_domain:
                raw_name = await asyncio.to_thread(_xtream_cache.lookup_name, provider_domain, stream_id)
                if raw_name:
                    provider_channel_name = re.sub(r'^[A-Z]{2,3}\s*:\s*', '', raw_name).strip() or raw_name
                provider_source_name = await asyncio.to_thread(_xtream_cache.lookup_provider_name, provider_domain)
                provider_tz = await asyncio.to_thread(_xtream_cache.lookup_timezone, provider_domain)
            logger.info("Channel resolved by name",
                        f"channel={rec_chan}, provider={provider_source_name}, stream_id={stream_id}, epg_channel={epg_channel_id}")
    if not start and rec_start is not None:
        # (astimezone, not timezone.utc: notify() rebinds `timezone` locally below)
        start = datetime.fromtimestamp(rec_start).astimezone().isoformat()

    # Comskip events carry no channel/start of their own, only the originating
    # job's stream meta. Match them the same channel-scoped way or not at all —
    # a title-only lookup lands on whichever channel happens to air that title.
    is_comskip = action.startswith('comskip_')
    # These say what is happening to a recording already announced.
    no_lookup = action in ('recording_interrupted', 'recording_resumed')

    if no_lookup:
        pass
    elif is_comskip:
        if epg_channel_id and title and (airtime or start):
            meta = await cache_find_catchup(title, airtime=airtime, download_ts=start, epg_channel_id=epg_channel_id, provider_source=provider_source_name, provider_tz=provider_tz)
    elif is_catchup and title:
        meta = await cache_find_catchup(title, airtime=airtime, download_ts=start, epg_channel_id=epg_channel_id, provider_source=provider_source_name, provider_tz=provider_tz)
    elif epg_channel_id and title and start:
        # Exact EPG lookup using resolved channel ID (for live/scheduled recordings)
        meta = await cache_find_catchup(title, download_ts=start, epg_channel_id=epg_channel_id)
    elif start and not channel_hint and not channel_clean:
        meta = await cache_find_program(None, title, start)
    elif SNAPPY_API_ENABLED and (title or channel_hint or channel_clean):
        meta, _ = await api_find_program(channel=channel_hint, title=title, start=start)
        used_api = bool(meta)
        if not meta and channel_clean and channel_clean != channel_hint:
            alt_meta, _ = await api_find_program(channel=channel_clean, title=title, start=start)
            if alt_meta:
                meta = alt_meta
            used_api = used_api or bool(alt_meta)
    if not meta and not is_comskip and not no_lookup:
        meta = await cache_find_program(channel_hint or channel_clean, title, start)

    # Whatever matched must air inside the recording's own window: a title-only
    # or API match can otherwise land on another channel's or day's airing.
    # Scheduled/started events carry no file yet, but do carry the times asked
    # for. (Not catch-ups: theirs can be the download time.)
    win_start, win_end = rec_start, rec_end
    if win_start is None and action.startswith('recording_'):
        win_start, win_end = _normalize_start(start), _normalize_start(end)
        if win_start is not None and win_end is None:
            win_end = win_start + 15 * 60
    if meta and win_start is not None:
        m_start = _normalize_start(meta.get('start'))
        m_stop = _normalize_start(meta.get('stop'))
        if not _overlaps_window(m_start, m_stop, win_start, win_end):
            logger.warning("EPG match outside recording window, dropped",
                           f"action={action}, matched={meta.get('channel')}@{meta.get('start')}, file={rec_file}")
            meta = None
            used_api = False

    # Comskip runs after the recording's sidecar is written; with no
    # channel-scoped match, that sidecar is the same recording's own record.
    if not meta and is_comskip:
        sidecar = await asyncio.to_thread(_read_recording_sidecar, rec_file)
        if sidecar:
            meta = {
                'title': sidecar.get('programme_name') or None,
                'channelName': sidecar.get('channel_name') or None,
                'desc': sidecar['description'],
            }
            logger.debug("Comskip metadata from sidecar", rec_file)

    # Debug: log EPG metadata found for catch-ups
    if is_catchup and meta:
        logger.debug(f"Catchup EPG metadata retrieved", f"channel={meta.get('channel')}, channelName={meta.get('channelName')}, title={meta.get('title')}, start={meta.get('start')}")

    # For catch-ups, prefer EPG start time over payload start time (payload may be download time, not air time)
    if action.startswith('catchup_') and meta and meta.get('start'):
        epg_start = meta.get('start')
        if epg_start and epg_start != start:
            logger.info("Overriding catch-up start time", f"{start} -> {epg_start}")
            start = epg_start
            # Recalculate local time from EPG timestamp
            start_dt = _parse_timestamp(epg_start)
            if start_dt:
                try:
                    from datetime import timezone
                    try:
                        from zoneinfo import ZoneInfo
                    except ImportError:
                        ZoneInfo = None

                    tz_name = os.environ.get('TZ')
                    if tz_name and ZoneInfo is not None:
                        try:
                            local_dt = start_dt.astimezone(ZoneInfo(tz_name))
                        except Exception:
                            local_dt = start_dt.astimezone()
                    else:
                        local_dt = start_dt.astimezone()

                    start_local = local_dt.strftime("%Y-%m-%d %I:%M %p %Z")
                    logger.debug("Recalculated start_local", start_local)
                except Exception as e:
                    logger.warning("Failed to recalculate start_local", str(e))

    # Use normalized title if available (important for catch-ups where apostrophes were replaced with spaces)
    program_name = title or (meta or {}).get("title") or "Unknown"
    job_id       = (payload or {}).get("job_id") or (payload or {}).get("job_id_full") or "Unknown"
    channel_name = _pick_channel_name(
        (payload or {}).get("channel"),
        (payload or {}).get("ch"),
        (payload or {}).get("channel_name"),
        (payload or {}).get("channelClean"),
        # Provider-specific name from Xtream API (e.g. "Bravo East" from Alpha)
        # takes priority over generic EPG display names (e.g. "Bravo HD")
        provider_channel_name,
        (meta or {}).get("channelName"),
        (meta or {}).get("displayName"),
        (meta or {}).get("channel"),
        channel_hint,
        channel_clean,
    ) or "Unknown"

    # Debug: log channel selection for catch-ups
    if is_catchup:
        logger.debug(f"Catchup channel selection", f"selected={channel_name}, payload_channel={payload.get('channel') if payload else None}, meta_channel={meta.get('channel') if meta else None}, meta_displayName={meta.get('displayName') if meta else None}")

    kind = (payload or {}).get("type") or (meta or {}).get("type")
    year = (payload or {}).get("year") or (meta or {}).get("year")

    # IMPORTANT: Preserve description from payload (schedule data) to avoid EPG enrichment picking wrong episode
    # This is especially important for recordings where multiple episodes may have the same air time in EPG cache
    payload_desc = (payload or {}).get("desc")
    desc_raw = payload_desc or (meta or {}).get("desc") or (meta or {}).get("description")
    desc_body = desc_raw

    # Debug: log description sources
    logger.debug(
        f"Description source for {action}",
        f"payload_desc_present={bool(payload_desc)}, payload_desc={payload_desc[:50] if payload_desc else 'None'}, epg_desc_present={bool((meta or {}).get('desc') or (meta or {}).get('description'))}"
    )

    # Debug: log what we got from EPG
    if is_catchup and meta:
        logger.debug("Catchup EPG metadata returned", f"keys={list(meta.keys())}, desc={desc_raw is not None}")

    # TMDB enrichment for movie actions
    tmdb_meta = None
    if TMDB_AVAILABLE and action.startswith("movie_"):
        try:
            tmdb_meta = await asyncio.to_thread(enrich_movie_metadata, program_name, (payload or {}).get("file"))
            if tmdb_meta:
                # Enrich with TMDB data - prioritize TMDB descriptions for movies
                if tmdb_meta.get('overview'):
                    desc_raw = tmdb_meta['overview']
                if not year and tmdb_meta.get('release_date'):
                    year = tmdb_meta['release_date'][:4]  # Extract year from YYYY-MM-DD
                if not kind:
                    genres = tmdb_meta.get('genres', [])
                    kind = ', '.join(genres[:3]) if genres else None  # First 3 genres
                # Store additional TMDB info for later use
                payload['tmdb_rating'] = tmdb_meta.get('vote_average')
                payload['tmdb_votes'] = tmdb_meta.get('vote_count')
                payload['tmdb_id'] = tmdb_meta.get('tmdb_id')
        except Exception as e:
            logger.warning("TMDB enrichment failed", str(e))

    # TMDB enrichment for series actions
    if TMDB_AVAILABLE and action.startswith("series_"):
        try:
            tmdb_meta = await asyncio.to_thread(enrich_series_metadata, program_name)
            if tmdb_meta:
                # Enrich with TMDB data - prioritize TMDB descriptions for TV series
                if tmdb_meta.get('overview'):
                    desc_raw = tmdb_meta['overview']
                if not year and tmdb_meta.get('first_air_date'):
                    year = tmdb_meta['first_air_date'][:4]  # Extract year from YYYY-MM-DD
                if not kind:
                    genres = tmdb_meta.get('genres', [])
                    kind = ', '.join(genres[:3]) if genres else None  # First 3 genres
                # Store additional TMDB info for later use
                payload['tmdb_rating'] = tmdb_meta.get('vote_average')
                payload['tmdb_votes'] = tmdb_meta.get('vote_count')
                payload['tmdb_id'] = tmdb_meta.get('tmdb_id')
        except Exception as e:
            logger.warning("TMDB series enrichment failed", str(e))

    # If enrichment filled in a description after we captured desc_body,
    # make sure the body mirrors the latest value so notifications include it.
    desc_body = desc_raw

    duration_min = (payload or {}).get("duration_min")

    # Calculate duration from start/end timestamps if not provided (common for catch-ups)
    if not duration_min and start and end:
        try:
            start_dt = _parse_timestamp(start)
            end_dt = _parse_timestamp(end)
            if start_dt and end_dt:
                duration_sec = (end_dt - start_dt).total_seconds()
                if duration_sec > 0:
                    duration_min = int(duration_sec / 60)
        except Exception:
            pass  # If calculation fails, leave duration_min as None

    filepath     = (payload or {}).get("file")
    # Rewrite catch-up filepath to include channel name (matches what metadata_fixer will rename to)
    if filepath and channel_name and channel_name != "Unknown":
        import os as _os
        _fname = _os.path.basename(filepath)
        if _fname.startswith("--"):
            _chan_fs = channel_name.replace(" ", "_")
            filepath = _os.path.join(_os.path.dirname(filepath), _chan_fs + _fname)

    # Scheduled/live recordings (Channel--Program--START--END--UUID) have no
    # other path that ever writes them a .meta.json — see
    # _write_recording_meta_json for why. Catch-up/movie/series recordings
    # already get theirs elsewhere (metadata_fixer.py / the VOD catalog).
    if action == "recording_completed" and filepath:
        _epg_data, _ = await _ensure_epg_index()
        await asyncio.to_thread(
            _write_recording_meta_json, filepath, channel_name, program_name,
            meta, _epg_data, desc_raw, provider_source_name,
        )

    # For finished items the real file is the source of truth for length — the
    # start/end window above is only what was asked for.  Candidates cover the
    # path as sent, the channel-prefixed name (metadata_fixer may have already
    # renamed it), and the remuxed .mkv if we were handed the pre-remux .ts.
    # Only ever raise the number: a still-being-written file probes short, so
    # a mid-remux race falls back to the window instead of under-reporting.
    if action.endswith("_completed"):
        _raw_file = (payload or {}).get("file")
        _cands = [_c for _c in (_raw_file, filepath) if _c]
        for _c in list(_cands):
            if _c.endswith(".ts"):
                _cands.append(_c[:-3] + ".mkv")
        for _cand in _cands:
            _probed = await asyncio.to_thread(_probe_duration_min, _cand)
            if _probed and (not duration_min or _probed > duration_min):
                duration_min = _probed
                logger.debug("Duration from file probe", f"{_probed} min | {_cand}")
                break

    error_msg    = (payload or {}).get("error")
    exit_code    = _as_int((payload or {}).get("exit_code"))
    exit_reason  = (payload or {}).get("exit_reason")
    scheduled_at = (payload or {}).get("scheduled_at")

    # suppress noise for *_exit with code==0
    if action.endswith("_exit"):
        if exit_code is None or exit_code == 0:
            return JSONResponse({"ok": True, "suppressed": True, "reason": "exit_code==0", "action": action})

    DESC_LIMIT = int(os.environ.get("NOTIFY_DESC_LIMIT", "900"))

    # Special handling for health warnings - keep them simple
    if action == "health_warn":
        lines = []
        if desc_raw:
            lines.append(desc_raw)
        if error_msg:
            lines.append(f"⚠️ {error_msg}")
        if exit_reason:
            lines.append(f"🧰 {exit_reason}")
        body = "\n".join(lines).strip() or "Server health check failed"
    else:
        lines = []
        part = _as_int((payload or {}).get("part"))
        lines.append(f"📺 {program_name}" + (f" (part {part})" if part else ""))

        # Add episode info for series (VOD) or extract from EPG description for scheduled/live recordings
        episode = (payload or {}).get("episode")
        if action.startswith("series_") and episode:
            lines.append(f"📋 Episode: {episode}")
        elif action in ("recording_scheduled", "recording_started", "recording_live_started") and desc_raw:
            # Split description into first line (episode header) and remainder
            if '\n' in desc_raw:
                first_line, remainder = desc_raw.split('\n', 1)
            else:
                first_line, remainder = desc_raw, ""

            match = re.match(r'^(S\d+E\d+)\s*(?:[-:]\s*)?(.*)$', first_line.strip())
            if match:
                episode_num = match.group(1).strip()
                episode_title = match.group(2).strip()
                if episode_title:
                    lines.append(f"📋 Episode: {episode_num} - {episode_title}")
                else:
                    lines.append(f"📋 Episode: {episode_num}")
                desc_body = remainder.strip()

        desc = safe_trim(desc_body, DESC_LIMIT)

        lines.append(f"🆔 Job ID: {job_id}")
        # Don't show channel for VOD items (movies, series) or when channel is Unknown
        if not (action.startswith("movie_") or action.startswith("series_")) and channel_name != "Unknown":
            lines.append(f"📡 Channel: {channel_name}")

        # Show timing info for recording-related actions
        if action in ("recording_scheduled", "recording_started", "recording_live_started"):
            if action == "recording_scheduled" and scheduled_at:
                lines.append(f"🗓️ Starts: {scheduled_at}")
            elif action in ("recording_started", "recording_live_started"):
                # For started recordings, show when it began
                if start_local:
                    lines.append(f"🕘 Started: {start_local}")
                elif scheduled_at:
                    lines.append(f"🕘 Started: {scheduled_at}")

            # Show end time if available
            if end_local:
                lines.append(f"🏁 Ends: {end_local}")

            # Calculate and display duration if both start and end times are available
            if start and end:
                try:
                    start_dt = _parse_timestamp(start)
                    end_dt = _parse_timestamp(end)
                    if start_dt and end_dt:
                        duration_sec = (end_dt - start_dt).total_seconds()
                        if duration_sec > 0:
                            duration_min = int(duration_sec / 60)
                            hours = duration_min // 60
                            minutes = duration_min % 60
                            if hours > 0:
                                lines.append(f"⏱️ Duration: {hours}h {minutes}m")
                            else:
                                lines.append(f"⏱️ Duration: {minutes}m")
                except Exception:
                    pass
        # Only show "Aired" for catchup and TV series (past content with original air dates)
        if action.startswith("catchup_") or action.startswith("series_"):
            aired_label = start_local or None
            if not aired_label:
                start_candidate = start
                if start_candidate:
                    aired_label = start_candidate
            if aired_label:
                lines.append(f"🕘 Aired: {aired_label}")

        header_bits = []
        if kind: header_bits.append(kind)
        if year: header_bits.append(f"({year})")
        if header_bits:
            lines.append("\n📝 " + " ".join(header_bits))
        elif desc:
            lines.append("\n📝")

        if desc:
            lines.append(desc)

        # Add TMDB rating for movies and TV series
        if (action.startswith("movie_") or action.startswith("series_")) and tmdb_meta:
            rating = tmdb_meta.get('vote_average')
            votes = tmdb_meta.get('vote_count')
            if rating:
                rating_str = f"⭐ TMDB: {rating:.1f}/10"
                if votes:
                    rating_str += f" ({votes:,} votes)"
                lines.append(f"\n{rating_str}")

        tail = []
        if action in ("recording_completed", "catchup_completed", "movie_completed", "series_completed"):
            if duration_min: tail.append(f"⏱️ {duration_min} min")
            if filepath:     tail.append(f"📁 {filepath}")

        if action == "comskip_completed":
            edl_flag = str((payload or {}).get("edl", "")).lower()
            tail.append(f"🎯 Breaks found: {'yes' if edl_flag == 'true' else 'no'}")

        if action.endswith("_failed") or action in ("server_error", "server_failed"):
            if error_msg:     tail.append(f"⚠️ {error_msg}")
            if exit_code is not None: tail.append(f"🔢 exit={exit_code}")
            if exit_reason:   tail.append(f"🧰 {exit_reason}")

        if no_lookup:
            lines.append("")
            for extra in ((payload or {}).get("detail"), f"⚠️ {error_msg}" if error_msg else None):
                if extra: lines.append(extra)

        if action.endswith("_exit") and (exit_code is not None or exit_reason):
            if exit_code is not None: tail.append(f"🔢 exit={exit_code}")
            if exit_reason:   tail.append(f"🧰 {exit_reason}")

        if tail:
            lines.append("\n" + " • ".join(tail))

        body = "\n".join(lines).strip()

    default_title = f"Snappier Event: {action}"
    action_meta = _ACTION_MAP.get(action, {"title": default_title, "priority": 0})
    push_title = action_meta["title"]
    if action == "recording_completed" and (payload or {}).get("cancelled"):
        push_title = "⏹️ Recording Cancelled, Partial File Saved"
    elif action == "recording_completed" and (payload or {}).get("ended_early"):
        push_title = "⚠️ Recording Ended Early"
    priority   = action_meta["priority"]

    # Answer 200 either way: the queue owns the retry, and a second one from
    # log_monitor would only hold up the events behind it.
    res, queued = await deliver(push_title, body, priority)

    # Defensive fallback: ensure action is always valid in response
    # This should never happen due to validation above, but guards against edge cases
    response_action = action if action else "unknown"

    return JSONResponse({
        "ok": True,
        "pushover": res,
        "queued": queued,
        "enriched": bool(meta),
        "used_api": used_api,
        "action": response_action
    })

@app.get('/https-capabilities')
async def https_caps():
    return JSONResponse({'hosts': _https_support})

@app.get('/health')
async def health():
    return JSONResponse({
        'ok': True,
        'ts': time.time(),
        'api_enabled': SNAPPY_API_ENABLED,
        'cache_stats': {
            'epg_hits': _cache_stats['epg_hits'],
            'epg_misses': _cache_stats['epg_misses'],
            'https_cache_size': len(_https_support),
            'https_cache_max': HTTPS_CACHE_MAX_SIZE,
            'https_probes_total': _cache_stats['https_probes'],
            'memory_warnings': _cache_stats['memory_warnings'],
            'epg_index_max': EPG_INDEX_MAX_SIZE
        }
    })

def validate_pushover_config():
    """Validate Pushover credentials are set and working"""
    if not PO_USER:
        logger.error("PUSHOVER_USER_KEY not set", "Notifications will fail")
        return False
    if not PO_TOKEN:
        logger.error("PUSHOVER_APP_TOKEN not set", "Notifications will fail")
        return False

    logger.info("Pushover credentials configured", f"user={PO_USER[:4]}...{PO_USER[-4:] if len(PO_USER) > 8 else ''}")
    return True

@app.on_event("startup")
async def startup_event():
    """Run initialization tasks on application startup"""
    # Validate configuration on startup
    validate_pushover_config()

    # Log API configuration
    if SNAPPY_API_ENABLED:
        logger.info("Snappy API enabled", f"base={SNAPPY_API_BASE}, timeout={SNAPPY_API_TIMEOUT}s")
    else:
        logger.info("Snappy API disabled")

    # Pre-load Xtream channel cache (stream_id → epg_channel_id)
    if _xtream_cache:
        try:
            await asyncio.to_thread(_xtream_cache.refresh, True)
            logger.info("Xtream channel cache loaded")
        except Exception as e:
            logger.warning("Xtream cache pre-load failed (will retry on first lookup)", str(e))

    # Show final startup message
    logger.info("Application startup complete.")

if __name__ == '__main__':
    import uvicorn
    host = os.environ.get('NOTIFICATION_HTTP_BIND', '0.0.0.0')
    port = int(os.environ.get('NOTIFICATION_HTTP_PORT', '9080'))

    uvicorn.run(
        app,
        host=host,
        port=port,
        log_level="info"
    )
