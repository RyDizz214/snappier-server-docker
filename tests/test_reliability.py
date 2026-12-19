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


class Guide(Quiet):
    def test_half_written_guide_keeps_the_good_one(self):
        for k in ("_epg_cache_data", "_epg_cache_mtime", "_epg_index"):
            self.patch(webhook, k, None)
        with tempfile.NamedTemporaryFile("w", suffix=".json") as f:
            self.patch(webhook, "EPG_CACHE", f.name)
            good = {"programmes": [{"title": "A", "channel": "x", "start": "20261219060000 +0000"}]}
            f.write(json.dumps(good)); f.flush(); os.utime(f.name, (1, 1))
            load = lambda: asyncio.run(webhook._ensure_epg_index())
            self.assertEqual(load()[0], good)
            f.truncate(20); os.utime(f.name, (2, 2))
            data, index = load()
            self.assertEqual(data, good)
            self.assertIn("x", index["by_channel"])
            f.seek(0); f.truncate(); f.write(json.dumps({"programmes": []})); f.flush(); os.utime(f.name, (3, 3))
            self.assertEqual(load()[0], {"programmes": []})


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
