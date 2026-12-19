"""Channel identification by provider channel name (offline, fake providers).

Run inside the image, where the webhook's dependencies are installed:
  docker run --rm --network none -v "$PWD:/src:ro" -w /src --entrypoint python3 \
    ghcr.io/rydizz214/snappier-server-docker:latest -B -m unittest discover -s tests -v
"""

import asyncio
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "scripts"), os.path.join(ROOT, "notify")]

PROVIDERS = [
    {"name": n, "url": f"https://{h}/xmltv.php?username=user1&password=s3cret"}
    for n, h in (("Alpha", "alpha.example"), ("Beta", "beta.example"), ("Gamma", "gamma.example"))
]
os.environ["EPG_URLS_JSON"] = json.dumps(PROVIDERS)

import requests  # noqa: E402
import enhanced_webhook as webhook  # noqa: E402
import guide_cache  # noqa: E402
import metadata_fixer  # noqa: E402
import xtream_cache  # noqa: E402

STREAMS = {
    "alpha.example": [(1, "US: BUZZR", "BUZZR.us"), (2, "US: FOX News Channel HD", "FoxNewsChannel.us"),
                    (3, "US: Twin", "TwinEast.us"), (4, "US: Twin", "TwinWest.us")],
    "beta.example": [(10, "US: FOX News Channel HD", "foxnewschannel.us")],
    "gamma.example": [(20, "US: BUZZR", "BuzzrTV.us"), (21, "US: Only Gamma", "OnlyGamma.us")],
}
T0, T1 = 1_800_000_000, 1_800_003_600


def fake_get(url, headers=None, **_):
    host = requests.compat.urlparse(url).hostname
    r = requests.Response()
    r.url = url
    ua = (headers or {}).get("User-Agent", "python-requests/2")
    if host == "gamma.example" and ua.startswith("python-requests"):
        r.status_code, r._content = 403, b"<html>403 Forbidden</html>"
        return r
    r.status_code = 200
    body = ([{"stream_id": s, "name": n, "epg_channel_id": e} for s, n, e in STREAMS[host]]
            if "get_live_streams" in url else {"server_info": {"timezone": "UTC"}})
    r._content = json.dumps(body).encode()
    return r


def reset_cache():
    for name in ("_cache", "_channel_names", "_stream_host_provider", "_provider_tz", "_name_index"):
        setattr(xtream_cache, name, {})
    xtream_cache._providers, xtream_cache._last_refresh, xtream_cache._name_index_built_at = [], 0, None


class Base(unittest.TestCase):
    def setUp(self):
        reset_cache()
        self.out = io.StringIO()
        for ctx in (mock.patch.object(requests, "get", fake_get), contextlib.redirect_stdout(self.out)):
            ctx.__enter__()
            self.addCleanup(ctx.__exit__, None, None, None)


class XtreamCache(Base):
    def test_provider_that_rejects_python_requests_loads(self):
        self.assertEqual([h[2] for h in xtream_cache.lookup_by_name("US: Only Gamma")], ["OnlyGamma.us"])

    def test_failure_is_logged_with_reason_but_no_credentials(self):
        def deny(url, **_):
            r = fake_get(url, headers={"User-Agent": "x"})
            if "gamma" in url:
                r.status_code = 403
            return r
        with mock.patch.object(requests, "get", deny):
            xtream_cache.refresh(force=True)
        self.assertIn("Gamma(HTTP 403)", self.out.getvalue())
        self.assertNotIn("s3cret", self.out.getvalue())

    def test_provider_filter(self):
        ids = lambda *a: sorted(h[2] for h in xtream_cache.lookup_by_name(*a))
        self.assertEqual(ids("US: BUZZR", "Alpha"), ["BUZZR.us"])
        self.assertEqual(ids("US__BUZZR", "gamma"), ["BuzzrTV.us"])
        for unknown in (None, "", "My Playlist"):
            self.assertEqual(ids("US: BUZZR", unknown), ["BUZZR.us", "BuzzrTV.us"])
        # The named provider does not carry that name: same answer as unfiltered.
        self.assertEqual(ids("US: Only Gamma", "Alpha"), ["OnlyGamma.us"])


class WebhookResolver(Base):
    def resolve(self, name, title, airing, provider=None):
        ev = {"title": title, "start": "20270115080000 +0000", "stop": "20270115090000 +0000"}
        guide = guide_cache.Guide({}, [dict(ev, channel=c) for c in airing])

        async def fake_guide():
            return guide
        with mock.patch.object(webhook, "_load_guide", fake_guide), \
                mock.patch.object(webhook, "_xtream_cache", xtream_cache):
            return asyncio.run(webhook._resolve_channel_by_name([name], title, T0, T1, provider))

    def test_recorded_provider_decides(self):
        both = ["BUZZR.us", "BuzzrTV.us"]
        self.assertEqual(self.resolve("US: BUZZR", "Password", both, "Alpha"), ("alpha.example", "1", "BUZZR.us"))
        self.assertEqual(self.resolve("US: BUZZR", "Password", both, "gamma"), ("gamma.example", "20", "BuzzrTV.us"))

    def test_unknown_provider_same_show_on_each_providers_id(self):
        # One ID per provider, same title and time: the same channel under
        # different IDs. The channel is known, the provider is not.
        self.assertEqual(self.resolve("US: BUZZR", "Password", ["BUZZR.us", "BuzzrTV.us"]), (None, None, "BUZZR.us"))

    def test_two_feeds_of_one_provider_stay_ambiguous(self):
        self.assertIsNone(self.resolve("US: Twin", "News", ["TwinEast.us", "TwinWest.us"]))
        self.assertEqual(self.resolve("US: Twin", "News", ["TwinWest.us"])[2], "TwinWest.us")


class FixerUsesPlaylist(Base):
    def test_description_comes_from_the_recorded_provider(self):
        seen = {}

        def fake_lookup(*a, **k):
            seen["epg"] = a[3]
            return None, None, "desc"
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "US__BUZZR--Password--20270115T030000-0500--20270115T040000-0500"
                                   "--3dc64f5a-eb76-49d8-b45e-b763a52d767a.ts.meta.json")
            with open(path, "w") as f:
                json.dump({"channel_name": "US: BUZZR", "programme_name": "Password", "playlistName": "gamma",
                           "start_time": "2027-01-15T08:00:00Z", "end_time": "2027-01-15T09:00:00Z",
                           "logo": "x", "description": ""}, f)
            with mock.patch.object(metadata_fixer, "epg_lookup_channel", fake_lookup), \
                    mock.patch.object(metadata_fixer, "_extract_timeshift_info", lambda *_: (None, None, None)):
                metadata_fixer.fix_file(path)
        self.assertEqual(seen["epg"], "BuzzrTV.us")


if __name__ == "__main__":
    unittest.main()
