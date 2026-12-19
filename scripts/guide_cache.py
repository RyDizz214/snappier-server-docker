"""Compact in-memory copy of the CLI's epg_cache.json (a million programmes, 400+ MB).

As Python objects the guide takes over 1 GB in every process that needs it, and three do. Here
each channel's programmes stay compressed until somebody asks for that channel, and titles point
at channels instead of programmes. About 200 MB per process and a few milliseconds per lookup."""
import ctypes
import json
import os
import re
import sys
import zlib

_CHANNELS, _PROGRAMMES = b'"channels":', b'"programmes":'


def title_key(title):
    """Title for comparing: lowercase, without punctuation and superscript tags (ᴸᶦᵛᵉ, ᴺᵉʷ)."""
    if isinstance(title, dict):   # {"_": "Title Text", "lang": "en"}
        title = title.get("_") or title.get("text")
    if not isinstance(title, str):
        return ""
    # Spacing Modifier Letters, Phonetic Extensions, Superscripts/Subscripts
    title = re.sub(r'[\u02b0-\u02ff\u1d2c-\u1dff\u2070-\u209f]+', '', title)
    title = re.sub(r'[^\w\s]', '', title)
    return re.sub(r'\s+', ' ', title).strip().lower()


class Guide:
    def __init__(self, channels, programmes):
        self.channels = channels
        self.count = 0
        self._packed, self._titles = {}, {}
        chan, run = None, []
        for prog in programmes:
            c = sys.intern(str(prog.get("channel") or "").lower())
            if c != chan:
                self._pack(chan, run)
                chan, run = c, []
            run.append(prog)
            self.count += 1
            key = title_key(prog.get("title"))
            if key and c:
                seen = self._titles.get(key, ())
                if c not in seen:
                    self._titles[key] = seen + (c,)
        self._pack(chan, run)

    def _pack(self, chan, run):
        if chan and run:
            blob = zlib.compress(json.dumps(run, ensure_ascii=False).encode("utf-8", "surrogatepass"), 1)
            self._packed[chan] = self._packed.get(chan, ()) + (blob,)

    def channel(self, chan):
        """Programmes of one channel, in guide order."""
        return [p for blob in self._packed.get((chan or "").lower(), ())
                for p in json.loads(zlib.decompress(blob).decode("utf-8", "surrogatepass"))]

    def titled(self, title):
        """Programmes with this title, on any channel."""
        key = title_key(title)
        return [p for c in self._titles.get(key, ()) for p in self.channel(c) if title_key(p.get("title")) == key]


def _items(f):
    """Programmes from the one-per-line list; ValueError when it does not end properly."""
    for line in f:
        line = line.strip()
        if line.startswith(b"]"):
            return
        if line:
            yield json.loads(line[:-1] if line.endswith(b",") else line)
    raise ValueError("the guide file ends in the middle of the programme list")


def load(path):
    """Read the guide. Raises ValueError for a file the CLI is still writing (it rewrites it in
    place) and OSError when there is none."""
    with open(path, "rb") as f:
        before = os.fstat(f.fileno())
        f.seek(max(0, before.st_size - 64))
        if not f.read().rstrip().endswith(b"}"):
            raise ValueError("the guide file is incomplete")
        f.seek(0)
        channels, guide = {}, None
        for line in f:
            line = line.strip()
            if line.startswith(_CHANNELS) and line.endswith(b"},"):
                channels = json.loads(line[len(_CHANNELS):-1])
            elif line == _PROGRAMMES + b" [":
                guide = Guide(channels, _items(f))
                break
        if guide is None:   # another layout: read it whole
            f.seek(0)
            data = json.load(f)
            guide = Guide(data.get("channels") or {}, data.get("programmes") or [])
        after = os.stat(path)
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise ValueError("the guide file changed while it was read")
    try:
        ctypes.CDLL(None).malloc_trim(0)   # hand the parsing memory back
    except (OSError, AttributeError):
        pass
    return guide
