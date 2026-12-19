"""log_monitor.sh against log lines captured from the real CLI 2.0.7-15.

See test_channel_lookup.py for how to run these.
"""

import http.server
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JOB = "d8a670f0-09be-491a-ab09-3c0704a90efc"
STEM = f"US__Test_Chan--Drops_Midway--20261219T005954-0500--20261219T010249-0500--{JOB}"


class LogMonitor(unittest.TestCase):
    def setUp(self):
        self.posts = posts = []

        class Hook(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200); self.end_headers()

            def do_POST(self):
                posts.append(json.loads(self.rfile.read(int(self.headers["content-length"]))))
                self.send_response(200); self.end_headers(); self.wfile.write(b'{"ok":true}')

            def log_message(self, *_):
                pass
        self.hook = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Hook)
        threading.Thread(target=self.hook.serve_forever, daemon=True).start()
        self.dir = tempfile.mkdtemp()
        self.log = os.path.join(self.dir, "server.log")
        open(self.log, "w").close()
        self.schedules = os.path.join(self.dir, "schedules.json")
        self.env = dict(os.environ, LOG=self.log, LOG_DIR=self.dir, STATE_FILE=self.dir + "/seek",
                   NOTIFY_URL=f"http://127.0.0.1:{self.hook.server_port}/notify", TZ="America/New_York",
                   SCHEDULES_PATH=self.schedules, RECORDINGS_DIR=self.dir, SCHEDULES=self.schedules,
                   SNAPPY_API_BASE="http://127.0.0.1:1")  # nothing listens there
        self.run_monitor()

    def run_monitor(self):
        self.proc = subprocess.Popen(["bash", os.path.join(ROOT, "scripts/log_monitor.sh")], env=self.env,
                                     start_new_session=True, stderr=subprocess.DEVNULL)
        time.sleep(1.5)

    def kill(self):
        try:
            os.killpg(self.proc.pid, 9)
        except ProcessLookupError:
            pass
        self.proc.wait()

    def tearDown(self):
        self.kill()
        self.hook.shutdown(); self.hook.server_close()

    def feed(self, *lines):
        """Write lines, wait until they are handled, return all payloads since the last call."""
        marker = "11111111-2222-4333-8444-555555555555"
        with open(self.log, "a") as f:
            for line in lines:
                f.write(f"[2026-12-19T06:00:50.907Z] {line}\n")
            f.write(f'[/SaveTVSeries] starting TV series "m" episode "m" download (job-id: {marker})\n')
        for _ in range(200):
            if any(p.get("job_id_full") == marker for p in self.posts):
                break
            if self.proc.poll() is not None:
                self.fail("log_monitor died")
            time.sleep(0.1)
        else:
            self.fail("log_monitor did not get through the lines")
        new = [p for p in self.posts if p.get("job_id_full") != marker]
        del self.posts[:]
        return new

    def actions(self, *lines):
        return [p["action"] for p in self.feed(*lines)]

    def start(self):
        self.feed("[/ScheduleRecording] immediate branch: starting recording now for Drops Midway on US: Test Chan",
                  f"[/ScheduleRecording] scheduling stop_{JOB} at 2026-12-19T06:02:49.000Z")

    def finish(self, stem):
        ts, mkv = (os.path.join(self.dir, stem + e) for e in (".ts", ".mkv"))
        with open(mkv, "w") as f:
            f.write("x")
        return self.feed(f"[remux] ffmpeg exited with code 0 for {stem}.ts", f"[remux] deleted: {ts}")

    def test_survives_an_unreachable_api(self):
        self.start()
        self.assertEqual([p["action"] for p in self.finish(STEM)], ["recording_completed"])
        self.assertIsNone(self.proc.poll())

    def test_drop_resume_and_both_parts(self):
        self.start()
        p, = self.feed(f'[recordings] job {JOB} "Drops Midway": the source dropped (the provider closed it) before its '
                       f'end time — carrying on into part 2 once a connection is free: {STEM}.part2.ts')
        self.assertEqual((p["action"], p["program"], p["channel"]), ("recording_interrupted", "Drops Midway", "US: Test Chan"))
        self.assertIn("part 2", p["detail"])
        self.assertEqual(self.feed(f'[recordings] job {JOB} "Drops Midway": part 2 could not connect (Error opening input '
                                   'files: Server returned 5XX Server Error reply) — trying again in 10 s, allowing it 60 s (try 3)'), [])
        p, = self.feed(f'[recordings] job {JOB} "Drops Midway": part 2 is recording after 3 tries — about 45 s after the source dropped')
        self.assertEqual((p["action"], p["detail"]), ("recording_resumed", "Recording again about 45 s after the source dropped"))
        self.assertEqual(self.feed(f'[recordings] job {JOB} "Drops Midway": the source dropped again; reconnected and still '
                                   'recording — 2 reconnects since the last notice, 2 in all'), [])
        first, second = self.finish(STEM), self.finish(STEM + ".part2")
        self.assertEqual([p.get("part") for p in first + second], [None, "2"])
        self.assertEqual({p["action"] for p in first + second}, {"recording_completed"})
        self.assertEqual(self.finish(STEM + ".part2"), [])  # still no duplicates

    def test_reconnect_at_the_first_try_is_not_logged_by_the_cli(self):
        self.start()
        drop = (f'[recordings] job {JOB} "Drops Midway": the source dropped (the provider closed it) before its end time — '
                f'carrying on into part 2 once a connection is free: {STEM}.part2.ts')
        self.assertEqual(self.actions(drop), ["recording_interrupted"])
        self.assertEqual(self.actions("GET /serverStats 200"), [])
        with open(os.path.join(self.dir, STEM + ".part2.ts"), "w") as f:
            f.write("video")
        p, = self.feed("GET /serverStats 200")
        self.assertEqual((p["action"], p["program"]), ("recording_resumed", "Drops Midway"))
        self.assertIn("part 2", p["detail"])
        self.assertEqual(self.actions("GET /serverStats 200"), [])
        done = self.finish(STEM) + self.finish(STEM + ".part2")
        self.assertEqual(done[0]["recorded_from"], "1797660050")  # the CLI's own time stamp of the start
        self.assertEqual([(p["action"], p.get("ended_early")) for p in done], [("recording_completed", None)] * 2)

    def test_drop_that_never_recovers(self):
        self.start()
        self.feed(f'[recordings] job {JOB} "Drops Midway": the source dropped (reset) before its end time — carrying on into part 2 once a connection is free: {STEM}.part2.ts')
        p, = self.finish(STEM)
        self.assertEqual((p["action"], p.get("ended_early")), ("recording_completed", "1"))

    def test_flapping_stream_is_capped(self):
        self.start()
        got = []
        for n in range(2, 8):
            got += self.actions(f'[recordings] job {JOB} "X": the source dropped (reset) before its end time — carrying on into part {n} once a connection is free: f.ts',
                                f'[recordings] job {JOB} "X": part {n} is recording after 1 tries — about 5 s after the source dropped')
        self.assertEqual(got, ["recording_interrupted", "recording_resumed"] * 3)

    NOTHING = ('[recordings] job %s "Drops Midway": nothing to record came from the source (no answer, or an empty one) (Error opening '
               'input files: Server returned 403 Forbidden (access denied)) — trying again in 15 s, allowing it 60 s (try %d)')

    def test_source_that_never_answers(self):
        self.start()
        self.assertEqual(self.feed(self.NOTHING % (JOB, 2)), [])
        p, = self.feed(self.NOTHING % (JOB, 3))
        self.assertEqual((p["action"], p["error"]), ("recording_interrupted", "Server returned 403 Forbidden (access denied)"))
        self.assertEqual(self.feed(self.NOTHING % (JOB, 4)), [])
        p, = self.feed(f"[saveLiveWithFFmpeg] job {JOB} produced NO output file (exit code 8): /r/{STEM}.ts")
        self.assertEqual((p["action"], p["exit_code"]), ("recording_failed", "8"))
        self.assertIn("403 Forbidden", p["error"])
        self.assertEqual(self.feed(f"[finalize] job {JOB}: nothing usable was recorded (file missing): /r/{STEM}.ts — skipping remux and comskip"), [])

    def test_late_start(self):
        self.start()
        self.feed(self.NOTHING % (JOB, 3))
        p, = self.feed(f"[recordings] job {JOB} \"Drops Midway\" is recording after 3 tries — about 1 min after the programme's start time")
        self.assertEqual(p["action"], "recording_resumed")

    def test_finalize_is_the_backstop(self):
        self.start()
        line = f"[finalize] job {JOB}: nothing usable was recorded (file empty): /r/{STEM}.ts — skipping remux and comskip"
        self.assertEqual(self.actions(line), ["recording_failed"])

    def test_early_cancel_is_not_a_failure(self):
        self.start()
        self.assertEqual(self.feed(
            f"Cancelling scheduled live TV recording {JOB}: start_time=2026-12-19T05:58:20Z, end_time=2026-12-19T06:03:25Z, channel_name=US: Test Chan",
            f"[finalize] job {JOB}: nothing usable was recorded (file missing): /r/{STEM}.ts — skipping remux and comskip"), [])

    def test_cancel_with_a_partial_file(self):
        self.start()
        self.feed(f"Cancelling scheduled live TV recording {JOB}: start_time=2026-12-19T05:58:20Z, end_time=2026-12-19T06:03:25Z, channel_name=US: Test Chan")
        p, = self.finish(STEM)
        self.assertEqual((p["action"], p.get("cancelled")), ("recording_completed", "1"))

    def test_comskip_without_commercials(self):
        line = f"[comskip] finished {STEM}.mkv code=%s edl=%s"
        for code, edl, want in (("0", "true", ("comskip_completed", "true")), ("1", "true", ("comskip_completed", "false")),
                                ("1", "false", ("comskip_failed", "false")), ("255", "false", ("comskip_failed", "false"))):
            p, = self.feed(line % (code, edl))
            self.assertEqual((p["action"], p["edl"]), want, code)

    def test_scheduled_start_time_and_full_description(self):
        with open(self.schedules, "w") as f:
            json.dump({JOB: {"programme_name": "Late Start", "channel_name": "US: Test Chan", "start_time": "2026-12-19T06:00:39Z",
                             "end_time": "2026-12-19T06:02:44Z", "description": "S5 E12 The Title\nThe plot."}}, f)
        self.feed(f"[/ScheduleRecording] scheduled branch: scheduling start_{JOB} at 2026-12-19T06:00:39.000Z",
                  f"[/ScheduleRecording] scheduling stop_{JOB} at 2026-12-19T06:02:44.000Z")
        p, = self.feed(f"[/ScheduleRecording] scheduled job callback: starting Late Start on US: Test Chan (job-id: {JOB})")
        self.assertEqual((p["action"], p["start_local"]), ("recording_started", "2026-12-19 01:00 AM EST"))
        self.assertEqual(self.finish(STEM)[0]["desc"], "S5 E12 The Title\nThe plot.")


    # ---- restarts ----

    def rotate(self):
        """What the CLI does at start, at midnight and at a size limit."""
        os.rename(self.log, os.path.join(self.dir, "20261219-0000-01-server.log"))
        open(self.log, "w").close()

    def write(self, *lines):
        with open(self.log, "a") as f:
            f.writelines(line + "\n" for line in lines)

    def finish_lines(self):
        with open(os.path.join(self.dir, STEM + ".mkv"), "w") as f:
            f.write("x")
        return f"[remux] ffmpeg exited with code 0 for {STEM}.ts", f"[remux] deleted: {self.dir}/{STEM}.ts"

    def test_events_while_stopped_are_sent_once_and_still_know_the_job(self):
        self.start()
        for rotated in (False, True):
            with self.subTest(rotated=rotated):
                self.assertEqual(self.actions(f'[recordings] job {JOB} "X": the source dropped (reset) before its end time — carrying '
                                              'on into part 2 once a connection is free: f.ts'), ["recording_interrupted"])
                self.kill()
                # Only reported when the interruption before the restart is remembered.
                self.write(f'[recordings] job {JOB} "X": part 2 is recording after 1 tries — about 5 s after the source dropped')
                if rotated:
                    self.rotate()
                self.run_monitor()
                p, = self.feed("later line")
                self.assertEqual((p["action"], p["program"], p["channel"]), ("recording_resumed", "Drops Midway", "US: Test Chan"))
                self.kill(); self.run_monitor()
                self.assertEqual(self.feed("later line"), [])

    def test_rotation_while_running(self):
        self.start()
        one, two = self.finish_lines()
        self.write(one)
        self.rotate()
        p, = self.feed(two)
        self.assertEqual(p["action"], "recording_completed")

    def test_a_line_that_kills_the_monitor_is_skipped_the_second_time(self):
        self.start()
        self.kill()
        inode, at = os.stat(self.log).st_ino, os.path.getsize(self.log)
        one, two = self.finish_lines()
        self.write(one, two)
        a, b = at + len(one) + 1, at + len(one) + len(two) + 2
        for state, expected in (("doing", ["recording_completed"]), ("retry", [])):
            with open(self.dir + "/seek", "w") as f:
                f.write(f"{inode} {a} {b} {state}\n")
            self.run_monitor()
            self.assertEqual(self.actions("later line"), expected, state)
            self.kill()

    def test_unusable_position_starts_at_the_end(self):
        self.kill()
        self.write(*self.finish_lines())
        for text in ("", "garbage", "1 2 3 done", f"{os.stat(self.log).st_ino} 5 999999 done"):
            with open(self.dir + "/seek", "w") as f:
                f.write(text)
            self.run_monitor()
            self.assertEqual(self.feed("later line"), [], text)
            self.kill()


if __name__ == "__main__":
    unittest.main()
