"""Webhook delivery, guide loading, sidecar upkeep and config recovery (offline).

See test_channel_lookup.py for how to run these.
"""

import asyncio
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "scripts"), os.path.join(ROOT, "notify")]

import enhanced_webhook as webhook  # noqa: E402
import metadata_fixer  # noqa: E402

JOB = "d8a670f0-09be-491a-ab09-3c0704a90efc"


def stamp(dt):
    return dt.strftime("%Y%m%dT%H%M%S+0000")


class Quiet(unittest.TestCase):
    def setUp(self):
        self.out = io.StringIO()
        for ctx in (contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(self.out)):
            ctx.__enter__()
            self.addCleanup(ctx.__exit__, None, None, None)

    def patch(self, obj, name, value):
        p = mock.patch.object(obj, name, value)
        p.start()
        self.addCleanup(p.stop)


class Delivery(Quiet):
    def setUp(self):
        super().setUp()
        webhook._notification_cache.clear()
        self.sent = []
        self.answers = []

        async def send(title, message, priority=0, **_):
            self.sent.append((title, message, priority))
            return self.answers.pop(0) if self.answers else {"status": 1}
        self.patch(webhook, "pushover_send", send)
        self.patch(webhook, "_xtream_cache", None)
        webhook._undelivered.clear()
        self.patch(webhook, "SNAPPY_API_ENABLED", False)
        self.patch(webhook, "EPG_CACHE", "/nonexistent")

    def run_notify(self, *payloads, settle=0.05):
        async def go():
            replies = []
            for p in payloads:
                async def receive(body=json.dumps(p).encode()):
                    return {"type": "http.request", "body": body}
                request = webhook.Request({"type": "http", "method": "POST", "headers": [], "path": "/notify"}, receive)
                replies.append(json.loads((await webhook.notify(request)).body))
            await asyncio.sleep(settle)
            return replies
        return asyncio.run(go())

    FAILED = {"action": "recording_failed", "job_id_full": JOB, "program": "Show", "channel": "X", "error": "Nothing was recorded"}

    def test_outage_is_retried_until_delivered(self):
        self.patch(webhook, "REDELIVERY_DELAYS", [0.01, 0.01, 0.01])
        self.answers = [{"ok": False, "error": "dns"}, {"ok": False, "status": 500}, {"status": 1}]
        reply, = self.run_notify(self.FAILED, settle=0.2)
        self.assertTrue(reply["queued"])
        self.assertEqual(len(self.sent), 3)
        self.assertEqual({(t, p) for t, _, p in self.sent}, {("❗ Recording Failed", 1)})
        self.assertIn("Delayed: this happened at", self.sent[-1][1])
        self.assertFalse(webhook._undelivered)

    def test_waiting_messages_keep_their_order(self):
        self.patch(webhook, "REDELIVERY_DELAYS", [0.05])
        self.answers = [{"ok": False, "error": "ConnectTimeout"}]
        self.run_notify(self.FAILED, {"action": "recording_resumed", "job_id_full": JOB, "program": "Show"}, settle=0.3)
        self.assertEqual([t for t, _, _ in self.sent], ["❗ Recording Failed"] * 2 + ["▶️ Recording Resumed"])
        self.assertFalse(webhook._undelivered)

    def test_gives_up_after_the_maximum_age(self):
        self.patch(webhook, "REDELIVERY_DELAYS", [0.01])
        self.patch(webhook, "REDELIVERY_MAX_AGE", 0)
        self.answers = [{"ok": False, "error": "x"}] * 2
        self.run_notify(self.FAILED)
        self.assertEqual(len(self.sent), 2)
        self.assertFalse(webhook._undelivered)

    def test_rejected_message_is_not_retried(self):
        self.patch(webhook, "REDELIVERY_DELAYS", [0.01])
        self.answers = [{"ok": False, "status": 400}]
        reply, = self.run_notify(self.FAILED)
        self.assertFalse(reply["queued"])
        self.assertEqual(len(self.sent), 1)

    def test_retry_after_a_crash_is_not_a_duplicate(self):
        boom = mock.AsyncMock(side_effect=[RuntimeError("x"), None])
        self.patch(webhook, "cache_find_program", boom)
        with self.assertRaises(RuntimeError):
            self.run_notify(self.FAILED)
        reply, = self.run_notify(self.FAILED)
        self.assertNotIn("deduplicated", reply)
        self.assertEqual(len(self.sent), 1)

    def test_gap_messages(self):
        self.run_notify({"action": "recording_interrupted", "job_id_full": JOB, "program": "Show", "channel": "US: X",
                         "detail": "The stream dropped.", "error": "502"},
                        {"action": "recording_completed", "job_id_full": JOB, "program": "Show", "channel": "X", "part": "2", "file": "/r/a.part2.mkv"})
        self.assertEqual((self.sent[0][0], self.sent[0][2]), ("⚠️ Recording Interrupted", 1))
        self.assertIn("The stream dropped.\n⚠️ 502", self.sent[0][1])
        self.assertTrue(self.sent[1][1].startswith("📺 Show (part 2)\n"))

    def test_missing_video_is_mentioned(self):
        with tempfile.TemporaryDirectory() as d:
            stem = f"{d}/X--Show--20261219T005954-0500--20261219T010954-0500--{JOB}"
            start = 1797659994   # the file name's start; it ends 600 s later
            for seconds, extra, note in ((540, {}, "About 1 min of video is missing"), (240, {}, "About 6 min of video is missing"),
                                         (580, {}, None), (905, {}, None), (None, {}, None),
                                         (240, {"recorded_from": str(start + 360)}, None),      # joined late, complete since then
                                         (240, {"cancelled": "1"}, None), (240, {"recorded_from": ""}, None)):
                self.sent.clear()
                self.patch(webhook, "_probe_seconds", lambda path, s=seconds: s)
                webhook._recent_notifications.clear() if hasattr(webhook, "_recent_notifications") else None
                self.run_notify({"action": "recording_completed", "job_id_full": f"{JOB}-{seconds}-{extra}", "program": "Show", "channel": "X",
                                 "file": stem + ".mkv", "recorded_from": str(start), **extra})
                with self.subTest(seconds=seconds, extra=extra):
                    if note:
                        self.assertIn(note, self.sent[0][1])
                    else:
                        self.assertNotIn("missing", self.sent[0][1])
            for hours in (0.5, 1, 2, 4):   # the usual half minute shows at any length
                ran = time.time() - hours * 3600
                stamp = [time.strftime("%Y%m%dT%H%M%S-0500", time.gmtime(t - 5 * 3600)) for t in (ran, time.time())]
                path = f"{d}/X--Show--{stamp[0]}--{stamp[1]}--{JOB}.mkv"
                with self.subTest(hours=hours):
                    self.assertTrue(webhook._missing_seconds({"recorded_from": str(int(ran))}, path, hours * 3600 - 33))
                    self.assertFalse(webhook._missing_seconds({"recorded_from": str(int(ran))}, path, hours * 3600 - 12))
            for seconds, missing in ((240, True), (600, False), (901, False)):
                self.sent.clear()
                self.patch(webhook, "_probe_seconds", lambda path, s=seconds: s)
                self.run_notify({"action": "recording_completed", "recorded_from": "window", "job_id_full": f"{JOB}-c{seconds}", "program": "Show", "channel": "X", "file": stem + ".mkv"})
                self.assertEqual("About 6 min of video is missing" in self.sent[0][1], missing, seconds)
            open(stem + ".part2.ts", "w").close()   # the rest is in another file
            self.sent.clear()
            self.patch(webhook, "_probe_seconds", lambda path: 240)
            self.run_notify({"action": "recording_completed", "job_id_full": JOB + "p", "program": "Show", "channel": "X",
                             "file": stem + ".mkv", "recorded_from": str(start)})
            self.assertNotIn("missing", self.sent[0][1])

    def test_cancelled_recording_is_not_called_complete(self):
        self.run_notify({"action": "recording_completed", "job_id_full": JOB, "program": "Show", "channel": "X", "cancelled": "1"})
        self.assertIn("Cancelled", self.sent[0][0])

    def test_scheduled_event_ignores_another_days_airing(self):
        async def found(*_, **__):
            return {"title": "Show", "channel": "x", "desc": "WRONG DAY", "start": "20261215220000 +0000", "stop": "20261215230000 +0000"}
        self.patch(webhook, "cache_find_program", found)
        p = {"action": "recording_scheduled", "job_id_full": JOB, "program": "Show", "channel": "X", "start": "2026-12-22T22:00:00+00:00"}
        self.run_notify(p, dict(p, job_id_full="other", start="2026-12-15T22:00:00+00:00"))
        self.assertNotIn("WRONG DAY", self.sent[0][1])
        self.assertIn("WRONG DAY", self.sent[1][1])


def prog(channel, title, start="20261219060000 +0000", stop="20261219070000 +0000", **kw):
    return {"channel": channel, "start": start, "stop": stop, "title": title, "desc": f"{title} on {channel}", "priority": 1, **kw}


CHANNELS = {"one.us": {"id": "one.us", "displayName": "Channel One", "icon": "http://logo/one"},
            "two.us": {"id": "two.us", "displayName": "Channel Two", "icon": "http://logo/two"}}


class Guide(Quiet):
    def setUp(self):
        super().setUp()
        self.patch(webhook, "_guide", None)
        self.patch(webhook, "_guide_mtime", None)
        self.file = tempfile.NamedTemporaryFile("wb", suffix=".json")
        self.addCleanup(self.file.close)
        self.patch(webhook, "EPG_CACHE", self.file.name)
        self.clock = 0

    def write(self, programmes, cut=None):
        """The CLI's own layout: one programme per line."""
        body = ('{\n  "cacheVersion": 2,\n  "channels": ' + json.dumps(CHANNELS) + ',\n  "xtreamUrls": {},\n  "programmes": [\n'
                + ",\n".join("    " + json.dumps(p, ensure_ascii=False) for p in programmes) + "\n  ]\n}\n").encode()
        self.put(body[:cut])

    def put(self, body):
        self.clock += 1
        self.file.seek(0); self.file.truncate(); self.file.write(body); self.file.flush()
        os.utime(self.file.name, (self.clock, self.clock))

    def load(self):
        return asyncio.run(webhook._load_guide())

    def find(self, *a):
        return asyncio.run(webhook.cache_find_program(*a))

    def test_reads_both_layouts_the_same(self):
        ps = [prog("One.us", "A"), prog("two.us", "Straße ᴺᵉʷ"), prog("One.us", "B", desc="back again")]
        self.write(ps)
        a = self.load()
        self.put(json.dumps({"channels": CHANNELS, "programmes": ps}).encode())
        b = self.load()
        self.assertIsNot(a, b)
        for g in (a, b):
            self.assertEqual((g.count, g.channels), (3, CHANNELS))
            self.assertEqual(g.channel("ONE.us"), [ps[0], ps[2]])
            self.assertEqual(g.titled("straße"), [ps[1]])
            self.assertEqual((g.channel("no"), g.channel(None), g.titled("")), ([], [], []))

    def test_half_written_guide_keeps_the_good_one(self):
        self.write([prog("one.us", "A")])
        good = self.load()
        for cut in (20, -4, -40, -150):
            self.write([prog("one.us", "B"), prog("two.us", "C")], cut=cut)
            self.assertIs(self.load(), good, cut)
            self.assertIs(metadata_guide(self.file.name, good), good, cut)
        # Cut inside a programme whose text happens to end with a brace.
        self.put(b'{\n  "channels": {},\n  "programmes": [\n    {"channel":"x","title":"{a}')
        self.assertIs(self.load(), good)
        self.write([])
        self.assertEqual(self.load().count, 0)

    def test_backup_lookup_needs_the_title(self):
        self.write([prog("one.us", "Other Show"), prog("two.us", "Show"), prog("two.us", "The Show Goes On")])
        self.load()
        start = "20261219060000 +0000"
        self.assertEqual(self.find("Channel Two", "SHOW!", start)["channelName"], "Channel Two")
        self.assertIsNone(self.find("Channel One", "Missing", start))
        self.assertIsNone(self.find(None, None, start))
        self.assertIsNone(self.find("Channel One", "Show", "20261219100000 +0000"))

    def test_backup_lookup_never_names_another_channel(self):
        self.write([prog("one.us", "Show"), prog("two.us", "Show"), prog("two.us", "Solo")])
        self.load()
        start = "20261219060000 +0000"
        m = self.find("Channel Nine", "Show", start)
        self.assertTrue(m["desc"])
        self.assertFalse({"channel", "channelName", "channelClean"} & set(m))
        self.assertNotIn("channel", self.find(None, "Show", start))
        self.assertEqual(self.find(None, "Solo", start)["channelName"], "Channel Two")

    def test_catchup_found_by_title_alone_gets_no_guessed_channel(self):
        self.write([prog("one.us", "Show"), prog("two.us", "Show"), prog("two.us", "Solo")])
        with mock.patch.object(metadata_fixer, "EPG_CACHE_PATH", self.file.name), mock.patch.object(metadata_fixer, "_guide", None):
            find = lambda *a, **k: metadata_fixer.epg_lookup_channel(*a, meta_start="20261219060000 +0000", **k)
            self.assertEqual(find("Show"), (None, None, "Show on one.us"))
            self.assertEqual(find("Solo")[:2], ("Channel Two", "http://logo/two"))
            self.assertEqual(find("Show", epg_channel_id="two.us")[:2], ("Channel Two", "http://logo/two"))

    def test_backup_lookup_prefers_the_channel_then_the_time(self):
        late = dict(start="20261219080000 +0000", stop="20261219090000 +0000")
        self.write([prog("one.us", "Show"), prog("two.us", "Show", **late), prog("two.us", "Show", desc="mine")])
        self.load()
        self.assertEqual(self.find("Channel Two", "Show", "20261219060000 +0000")["desc"], "mine")


def metadata_guide(path, current):
    with mock.patch.object(metadata_fixer, "EPG_CACHE_PATH", path), mock.patch.object(metadata_fixer, "_guide", current), \
            mock.patch.object(metadata_fixer, "_guide_mtime", 0):
        return metadata_fixer._load_guide()


class Sidecars(Quiet):
    def setUp(self):
        super().setUp()
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.meta = os.path.join(self.dir.name, "metaData")
        os.mkdir(self.meta)
        self.patch(metadata_fixer, "METADATA_DIR", self.meta)
        self.patch(metadata_fixer, "RECORDING_DIRS", [self.dir.name])

    def sidecar(self, start, end, data='{"description": "d"}', age=7200):
        path = os.path.join(self.meta, f"C--P--{stamp(start)}--{stamp(end)}--{JOB}.ts.meta.json")
        with open(path, "w") as f:
            f.write(data)
        os.utime(path, (time.time() - age,) * 2)
        return path

    def test_waiting_recording_keeps_its_sidecar(self):
        now, hour = datetime.now(timezone.utc), timedelta(hours=1)
        path = self.sidecar(now - 3 * hour, now + hour)
        self.assertEqual(metadata_fixer.cleanup_orphans(), 0)
        self.assertTrue(os.path.exists(path))
        os.unlink(path)
        self.sidecar(now - 4 * hour, now - 3 * hour, age=60)  # just written
        self.assertEqual(metadata_fixer.cleanup_orphans(), 0)
        self.sidecar(now - 4 * hour, now - 3 * hour)
        self.assertEqual(metadata_fixer.cleanup_orphans(), 1)

    def test_one_bad_sidecar_does_not_stop_the_scan(self):
        now = datetime.now(timezone.utc)
        self.sidecar(now, now, '{"description": null}')
        self.sidecar(now, now + timedelta(hours=1), '[1]')
        self.assertEqual(metadata_fixer.scan()[1], 2)
        metadata_fixer.scan()
        self.assertEqual(self.out.getvalue().count("skipped: AttributeError"), 1)

    def test_write_keeps_what_the_cli_added_meanwhile(self):
        now = datetime.now(timezone.utc)
        path = self.sidecar(now, now, '{"programme_name": "P", "channel_name": "C", "description": ""}')

        def slow_lookup(*_, **__):
            with open(path, "w") as f:
                json.dump({"programme_name": "P", "channel_name": "C", "description": "", "comskip": {"done": True}}, f)
            return None, None, "The plot"
        self.patch(metadata_fixer, "epg_lookup_channel", slow_lookup)
        self.patch(metadata_fixer, "xtream_cache", None)
        self.patch(metadata_fixer, "_extract_timeshift_info", lambda *_: (None, None, None))
        metadata_fixer.fix_file(path)
        with open(path) as f:
            data = json.load(f)
        self.assertEqual((data["description"], data["comskip"]), ("The plot", {"done": True}))


class ConfigRecovery(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.cfg, self.bak = self.dir + "/config.json", self.dir + "/last-good"
        with open(os.path.join(ROOT, "entrypoint.sh")) as f:
            self.code = re.search(r'"\$\{CONFIG_BACKUP\}" <<\'PY\'.*?\n(.*?)\nPY\n', f.read(), re.S).group(1)

    def run_with(self, text):
        with open(self.cfg, "w") as f:
            f.write(text)
        env = dict(os.environ, SNAPPIER_API_TOKEN="tok")
        r = subprocess.run([sys.executable, "-", self.cfg, self.bak], input=self.code, env=env, text=True, capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(self.cfg) as f:
            return f.read()

    def test_all(self):
        self.assertEqual(json.loads(self.run_with("")), {"api_token": "tok"})        # fresh install
        os.unlink(self.bak)
        self.assertEqual(self.run_with('{"trust'), '{"trust')                        # nothing to restore: hands off
        good = {"trust_proxy": True, "api_token": "tok"}
        self.run_with(json.dumps(good))
        self.assertEqual(os.stat(self.bak).st_mode & 0o777, 0o600)
        for broken in ('{"trust', "", "[]"):
            self.assertEqual(json.loads(self.run_with(broken)), good)


if __name__ == "__main__":
    unittest.main()
