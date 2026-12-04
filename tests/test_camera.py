"""Tests for camera.py and the camera image at the end of a print (no network; ffmpeg is faked).

Run:  python3 -m unittest discover -s tests
"""
import logging
import os
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from datetime import datetime
from unittest import mock
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import testenv  # noqa: E402
import app  # noqa: E402
import camera  # noqa: E402
import mqtt_listener as ml  # noqa: E402

TZ = ZoneInfo("Europe/Brussels")
CODE = "a/b@c:12"   # with characters that get encoded in a URL


def jpeg(n):
    return camera.SOI + bytes([n]) * 10 + camera.EOI


class HelpersTest(unittest.TestCase):
    def test_rtsp_url_quotes_code(self):
        self.assertEqual(camera.rtsp_url("192.0.2.10", CODE),
                         "rtsps://bblp:a%2Fb%40c%3A12@192.0.2.10:322/streaming/live/1")

    def test_redact(self):
        url = camera.rtsp_url("192.0.2.10", CODE)
        for text in (f"{url}: Connection refused", f"error with {CODE}", "rtsps://bblp:anything-goes@host:322/x"):
            out = camera.redact(text, CODE)
            self.assertNotIn(CODE, out)
            self.assertNotIn("a%2Fb%40c%3A12", out)
            self.assertNotIn("anything-goes", out)
        self.assertIn("rtsps://bblp:***@192.0.2.10", camera.redact(url))

    def test_cmd_has_tcp_and_single_frame(self):
        cmd = camera.ffmpeg_cmd("rtsps://x", single=True)
        self.assertIn("tcp", cmd)
        self.assertEqual(cmd[cmd.index("-frames:v") + 1], "1")
        self.assertIn("-vf", camera.ffmpeg_cmd("rtsps://x"))

    def test_frame_parser_across_chunks(self):
        p = camera.FrameParser()
        data = b"rommel" + jpeg(1) + jpeg(2) + jpeg(3)
        out = []
        for i in range(0, len(data), 7):
            out += p.feed(data[i:i + 7])
        self.assertEqual(out, [jpeg(1), jpeg(2), jpeg(3)])
        self.assertEqual(p.feed(b"\xff"), [])


class SnapshotTest(unittest.TestCase):
    def run_result(self, code, out=b"", err=b""):
        return subprocess.CompletedProcess([], code, stdout=out, stderr=err)

    def test_ok(self):
        with mock.patch("subprocess.run", return_value=self.run_result(0, jpeg(5))) as run:
            self.assertEqual(camera.grab_snapshot("10.0.0.2", CODE), jpeg(5))
        self.assertIn(camera.rtsp_url("10.0.0.2", CODE), run.call_args[0][0])

    def test_error_is_redacted(self):
        err = f"{camera.rtsp_url('10.0.0.2', CODE)}: Connection refused\n".encode()
        with mock.patch("subprocess.run", return_value=self.run_result(1, err=err)):
            with self.assertRaises(camera.CameraError) as cm:
                camera.grab_snapshot("10.0.0.2", CODE)
        self.assertIn("Connection refused", str(cm.exception))
        self.assertNotIn("a%2Fb%40c%3A12", str(cm.exception))

    def test_timeout_and_missing_ffmpeg(self):
        with mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired("ffmpeg", 1)):
            self.assertRaises(camera.CameraError, camera.grab_snapshot, "10.0.0.2", CODE)
        with mock.patch("subprocess.run", side_effect=FileNotFoundError):
            self.assertRaises(camera.CameraError, camera.grab_snapshot, "10.0.0.2", CODE)


FAKE_FFMPEG = textwrap.dedent("""\
    #!{python}
    import sys, time
    n = 0
    while True:
        sys.stdout.buffer.write(b"\\xff\\xd8" + bytes([n % 256]) * 50 + b"\\xff\\xd9")
        sys.stdout.buffer.flush()
        n += 1
        time.sleep(0.05)
""")


class LiveStreamTest(unittest.TestCase):
    """Camera with a fake ffmpeg that keeps writing JPEGs."""

    def setUp(self):
        self.bindir = tempfile.mkdtemp()
        path = os.path.join(self.bindir, "ffmpeg")
        with open(path, "w") as fh:
            fh.write(FAKE_FFMPEG.format(python=sys.executable))
        os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)
        patcher = mock.patch.dict(os.environ, {"PATH": self.bindir + os.pathsep + os.environ["PATH"]})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_shared_stream_stops_when_idle(self):
        cam = camera.Camera("10.0.0.2", CODE, idle=0.3)
        self.addCleanup(cam.close)
        a, b = cam.frames(stall=5), cam.frames(stall=5)
        fa, fb = next(a), next(b)
        self.assertTrue(fa.startswith(camera.SOI) and fb.startswith(camera.SOI))
        proc = cam.proc
        self.assertIsNotNone(proc)
        self.assertIsNotNone(cam.latest())
        next(a)
        a.close()
        b.close()
        self.assertEqual(cam.viewers, 0)
        deadline = time.monotonic() + 5
        while cam.thread is not None and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertIsNone(cam.thread)
        self.assertIsNotNone(proc.poll())        # ffmpeg has stopped
        self.assertIsNone(cam.latest())
        self.assertTrue(next(cam.frames(stall=5)).startswith(camera.SOI))   # and starts again

    def test_silent_camera_is_connected_again(self):
        with open(os.path.join(self.bindir, "ffmpeg"), "w") as fh:
            fh.write(FAKE_FFMPEG.format(python=sys.executable).replace("time.sleep(0.05)", "time.sleep(60)"))
        with mock.patch.object(camera, "SILENT_SECONDS", 0.2), mock.patch.object(camera, "RETRY_SECONDS", 0.1), \
                self.assertLogs("bambu_monitor.camera", logging.WARNING):
            cam = camera.Camera("10.0.0.2", CODE)
            self.addCleanup(cam.close)
            frames = cam.frames(stall=5)
            next(frames)
            next(frames)   # from a second ffmpeg: one gives a single image
            frames.close()

    def test_old_image_is_not_shown_to_a_new_viewer(self):
        cam = camera.Camera("10.0.0.2", CODE)
        with mock.patch.object(cam, "_touch_and_start"):
            with cam.cond:
                cam._publish(jpeg(1))
            self.assertEqual(next(cam.frames(stall=0.05)), jpeg(1))
            cam.frame_at -= 60
            self.assertEqual(list(cam.frames(stall=0.05)), [])

    def test_new_viewer_ends_the_wait_between_attempts(self):
        cam = camera.Camera("10.0.0.2", CODE, idle=0.2)
        tries = []
        with mock.patch.object(camera, "RETRY_SECONDS", 30), \
                mock.patch.object(cam, "_stream_once", side_effect=lambda: tries.append(time.monotonic())):
            list(cam.frames(stall=0.1))
            self.assertEqual(len(tries), 1)
            list(cam.frames(stall=0.1))
            self.assertEqual(len(tries), 2)
            cam.close()

    def test_manager_replaces_on_new_code(self):
        m = camera.CameraManager()
        c1 = m.get(1, "10.0.0.2", "x")
        self.assertIs(m.get(1, "10.0.0.2", "x"), c1)
        c2 = m.get(1, "10.0.0.2", "y")
        self.assertIsNot(c2, c1)
        self.assertTrue(c1.closed)
        self.assertIs(m.peek(1), c2)


def report(state, task="1001"):
    return {"print": {"gcode_state": state, "subtask_name": "Bed_scraper", "task_id": task, "print_error": 0}}


class EndSnapshotTest(unittest.TestCase):
    def setUp(self):
        testenv.reset()
        with ml.connect_db(app.DB_PATH) as db:
            self.printer_id = db.execute("INSERT INTO printers (name, ip, serial, access_code, mqtt_enabled) "
                                         "VALUES ('P2S', '10.0.0.2', 'SER', ?, 1)", (CODE,)).lastrowid
        self.calls = []

    def tracker(self):
        t = ml.PrinterTracker(self.printer_id, "P2S", app.DB_PATH)
        t.snapshotter = lambda print_id, status: self.calls.append((print_id, status))
        return t

    def test_called_on_finish_and_failed(self):
        t = self.tracker()
        t.handle(report("RUNNING", "1"))
        t.handle(report("FINISH", "1"))
        t.handle(report("RUNNING", "2"))
        t.handle(report("FAILED", "2"))
        self.assertEqual(self.calls, [(1, "succeeded"), (2, "failed")])

    def test_not_called_when_end_not_seen_live(self):
        self.tracker().handle(report("RUNNING"))
        self.calls.clear()
        self.tracker().handle(report("FINISH"))    # listener restarts after the end
        self.assertEqual(self.calls, [])

    def test_notification_gets_the_end_photo(self):
        sent = []
        t = ml.PrinterTracker(1, "P2S", app.DB_PATH, notifier=lambda *a, **k: sent.append(k))
        t.snapshotter = lambda print_id, status: lambda: b"jpeg"
        t.handle({"print": {"gcode_state": "RUNNING", "task_id": "9", "subtask_name": "x"}})
        t.handle({"print": {"gcode_state": "FINISH", "task_id": "9"}})
        self.assertEqual((sent[0]["picture"](), sent[0]["path"]), (b"jpeg", f"/print/{t.last_print}"))

    def test_snapshotter_error_does_not_break_tracking(self):
        t = self.tracker()
        t.snapshotter = mock.Mock(side_effect=RuntimeError("broken"))
        t.handle(report("RUNNING"))
        with self.assertLogs("bambu_monitor.mqtt", logging.ERROR):
            t.handle(report("FINISH"))
        with ml.connect_db(app.DB_PATH) as db:
            self.assertEqual(db.execute("SELECT status FROM prints").fetchone()[0], "succeeded")

    # ---------- save_snapshot ----------

    def new_print(self, photos=(), cover_index=None):
        with ml.connect_db(app.DB_PATH) as db:
            pid = db.execute("INSERT INTO prints (name) VALUES ('x')").lastrowid
            ids = [db.execute("INSERT INTO files (print_id, kind, stored_name, original_name) VALUES (?, 'photo', ?, ?)",
                              (pid, f"s{i}.jpg", name)).lastrowid for i, name in enumerate(photos)]
            if cover_index is not None:
                db.execute("UPDATE prints SET cover_file_id = ? WHERE id = ?", (ids[cover_index], pid))
        return pid, ids

    def save(self, pid):
        return ml.save_snapshot(app.DB_PATH, app.UPLOAD_DIR, pid, jpeg(9), "succeeded", datetime(2026, 11, 22, 15, 30, tzinfo=TZ))

    def cover(self, pid):
        with app.app.test_request_context():
            return app.get_db().execute(f"SELECT {app.COVER_SQL} FROM prints p WHERE p.id = ?", (pid,)).fetchone()[0]

    def test_becomes_cover_without_photos(self):
        pid, _ = self.new_print()
        fid = self.save(pid)
        with ml.connect_db(app.DB_PATH) as db:
            f = db.execute("SELECT * FROM files WHERE id = ?", (fid,)).fetchone()
        self.assertEqual((f["kind"], f["original_name"], f["size"]), ("photo", "camera-succeeded-20261122-1530.jpg", 14))
        with open(os.path.join(app.UPLOAD_DIR, f["stored_name"]), "rb") as fh:
            self.assertEqual(fh.read(), jpeg(9))
        self.assertEqual(self.cover(pid), f["stored_name"])

    def test_replaces_thumbnail_as_cover(self):
        pid, ids = self.new_print(["thumbnail-plate-1.png", "makerworld-cover.jpg"])
        fid = self.save(pid)
        with ml.connect_db(app.DB_PATH) as db:
            stored = db.execute("SELECT stored_name FROM files WHERE id = ?", (fid,)).fetchone()[0]
        self.assertEqual(self.cover(pid), stored)

    def test_keeps_earlier_real_photo(self):
        pid, ids = self.new_print(["thumbnail-plate-1.png", "own.jpg"])
        self.save(pid)
        self.assertEqual(self.cover(pid), "s1.jpg")

    def test_keeps_chosen_cover(self):
        pid, ids = self.new_print(["own.jpg", "second.jpg"], cover_index=1)
        self.save(pid)
        self.assertEqual(self.cover(pid), "s1.jpg")

    def test_deleted_print_removes_file(self):
        before = set(os.listdir(app.UPLOAD_DIR))
        self.assertRaises(LookupError, self.save, 999)
        self.assertEqual(set(os.listdir(app.UPLOAD_DIR)), before)

    def test_worker_skips_when_liveview_is_off(self):
        sup = ml.Supervisor(app.DB_PATH)
        cfg = sup.configs()[self.printer_id]
        tracker = mock.MagicMock()
        tracker.live.return_value = {"liveview_off": True}
        sup.trackers[self.printer_id] = tracker
        with mock.patch("camera.grab_snapshot") as grab, self.assertLogs("bambu_monitor.mqtt", logging.WARNING) as logs:
            sup._snapshot_worker(cfg, 1, "succeeded")
        grab.assert_not_called()
        self.assertIn("LAN Only Liveview is off", "\n".join(logs.output))

    def test_waiting_for_the_photo(self):
        sup = ml.Supervisor(app.DB_PATH)
        sup.cfgs = sup.configs()
        pid = self.new_print([])[0]
        for grab, expected in (({"return_value": b"jpeg"}, b"jpeg"), ({"side_effect": camera.CameraError("no")}, None)):
            with mock.patch("camera.grab_snapshot", **grab), mock.patch.object(ml, "save_snapshot"), self.assertLogs("bambu_monitor.mqtt"):
                self.assertEqual(sup.take_snapshot(self.printer_id, pid, "succeeded")(), expected)
        self.assertIsNone(sup.take_snapshot(999, pid, "succeeded"))

    def test_picture_now(self):
        sup = ml.Supervisor(app.DB_PATH)
        sup.cfgs = sup.configs()
        sup.trackers[self.printer_id] = ml.PrinterTracker(self.printer_id, "P2S", app.DB_PATH)
        with mock.patch("camera.grab_snapshot", return_value=b"new") as grab:
            self.assertEqual(sup.picture_now(self.printer_id), b"new")
            with mock.patch.object(sup.recorder, "picture", return_value=b"recorded"):   # no second connection
                self.assertEqual(sup.picture_now(self.printer_id), b"recorded")
            sup.trackers[self.printer_id].state = {"ipcam": {"rtsp_url": "disable"}}
            self.assertIsNone(sup.picture_now(self.printer_id))
        self.assertEqual(grab.call_count, 1)

    def test_worker_logs_redacted_and_continues(self):
        sup = ml.Supervisor(app.DB_PATH)
        cfg = sup.configs()[self.printer_id]
        err = camera.CameraError(f"failed: {camera.rtsp_url('10.0.0.2', CODE)}")
        with mock.patch("camera.grab_snapshot", side_effect=err), \
                self.assertLogs("bambu_monitor.mqtt", logging.WARNING) as logs:
            sup._snapshot_worker(cfg, 1, "succeeded")
        out = "\n".join(logs.output)
        self.assertIn("camera image for print 1 failed", out)
        self.assertNotIn("a%2Fb%40c%3A12", out)
        self.assertNotIn(CODE, out)


class CameraRoutesTest(unittest.TestCase):
    def setUp(self):
        testenv.reset()
        app.cameras = camera.CameraManager()
        app._snapshots.clear()
        self.c = app.app.test_client()
        with ml.connect_db(app.DB_PATH) as db:
            db.execute("INSERT INTO printers (name, ip, access_code) VALUES ('with', '10.0.0.2', ?)", (CODE,))
            db.execute("INSERT INTO printers (name) VALUES ('without')")

    def test_404_without_camera_settings(self):
        self.assertEqual(self.c.get("/printers/2/camera.mjpg").status_code, 404)
        self.assertEqual(self.c.get("/printers/2/snapshot.jpg").status_code, 404)
        self.assertEqual(self.c.get("/printers/9/snapshot.jpg").status_code, 404)

    def test_snapshot(self):
        with mock.patch("camera.grab_snapshot", return_value=jpeg(4)):
            r = self.c.get("/printers/1/snapshot.jpg")
        self.assertEqual((r.status_code, r.mimetype, r.data), (200, "image/jpeg", jpeg(4)))

    def test_snapshot_cached(self):
        with mock.patch("camera.grab_snapshot", return_value=jpeg(4)) as grab:
            for _ in range(3):
                self.assertEqual(self.c.get("/printers/1/snapshot.jpg").data, jpeg(4))
            self.assertEqual(grab.call_count, 1)
            with mock.patch.object(app, "SNAPSHOT_CACHE_SECONDS", 0):
                self.c.get("/printers/1/snapshot.jpg")
            self.assertEqual(grab.call_count, 2)

    def test_snapshot_failure_cached_too(self):
        with mock.patch("camera.grab_snapshot", side_effect=camera.CameraError("gone")) as grab:
            codes = [self.c.get("/printers/1/snapshot.jpg").status_code for _ in range(3)]
        self.assertEqual((codes, grab.call_count), ([502] * 3, 1))

    def test_snapshot_cache_follows_new_code(self):
        with mock.patch("camera.grab_snapshot", return_value=jpeg(4)) as grab:
            self.c.get("/printers/1/snapshot.jpg")
            with ml.connect_db(app.DB_PATH) as db:
                db.execute("UPDATE printers SET access_code = 'nieuw' WHERE id = 1")
            self.c.get("/printers/1/snapshot.jpg")
        self.assertEqual(grab.call_count, 2)

    def test_snapshot_prefers_running_live_stream(self):
        cam = app.cameras.get(1, "10.0.0.2", CODE)
        with mock.patch.object(cam, "latest", return_value=jpeg(7)), mock.patch("camera.grab_snapshot") as grab:
            self.assertEqual(self.c.get("/printers/1/snapshot.jpg").data, jpeg(7))
        grab.assert_not_called()

    def test_running_print_card_shows_snapshot(self):
        with ml.connect_db(app.DB_PATH) as db:
            db.execute("INSERT INTO prints (id, name, status, printer_id) VALUES "
                       "(1, 'running', 'printing', 1), (2, 'done', 'succeeded', 1), (3, 'no camera', 'printing', 2), "
                       "(4, 'with photo', 'printing', 1)")
            db.execute("INSERT INTO files (print_id, kind, stored_name, original_name) VALUES (4, 'photo', 'f.jpg', 'f.jpg')")
            db.execute("INSERT INTO prints (id, name, status, printer_id) VALUES (5, 'thumb', 'printing', 1), "
                       "(6, 'thumb gekozen', 'printing', 1)")
            db.execute("INSERT INTO files (id, print_id, kind, stored_name, original_name) VALUES "
                       "(50, 5, 'photo', 't5.png', 'thumbnail-plate-1.png'), (60, 6, 'photo', 't6.png', 'thumbnail-plate-1.png')")
            db.execute("UPDATE prints SET cover_file_id = 60 WHERE id = 6")
        html = self.c.get("/").get_data(as_text=True)
        self.assertEqual(html.count('class="livesnap"'), 2)                      # prints 1 and 5
        self.assertIn('data-print="5" data-fallback="/thumb/600/t5.png"', html)   # thumbnail replaced, kept as fallback
        self.assertIn('src="/thumb/600/t6.png"', html)                             # a chosen cover stays
        self.assertIn('src="/thumb/600/f.jpg"', html)                              # an own photo stays
        self.assertIn('data-printer="1" data-print="1"', html)
        self.assertIn("/printers/1/snapshot.jpg", html)
        self.assertEqual(html.count('<span>No photo</span>'), 2)                   # done + no camera
        self.assertNotIn(CODE, html)

    def test_snapshot_error_details_only_in_the_log(self):
        err = camera.CameraError(f"[Errno 111] {camera.rtsp_url('10.0.0.2', CODE)} {CODE} gone")
        with mock.patch("camera.grab_snapshot", side_effect=err), \
                self.assertLogs(app.app.logger, logging.WARNING) as logs:
            first, cached = (self.c.get("/printers/1/snapshot.jpg") for _ in range(2))
        for r in (first, cached):
            self.assertEqual((r.status_code, r.mimetype), (502, "text/plain"))
            self.assertEqual(r.get_data(as_text=True), app.SNAPSHOT_FAILED)
        self.assertEqual(len(logs.output), 1)   # once per attempt, not per request
        self.assertIn("Errno 111", logs.output[0])
        self.assertNotIn("a%2Fb%40c%3A12", logs.output[0])
        self.assertNotIn(CODE, logs.output[0])

    def test_stream_sends_multipart_frames(self):
        fake = mock.Mock(frames=lambda: iter([jpeg(1), jpeg(2)]))
        with mock.patch.object(app.cameras, "get", return_value=fake):
            r = self.c.get("/printers/1/camera.mjpg")
            body = r.get_data()
        self.assertTrue(r.content_type.startswith("multipart/x-mixed-replace; boundary=frame"))
        self.assertEqual(body.count(b"--frame\r\nContent-Type: image/jpeg"), 2)
        self.assertIn(jpeg(2), body)

    def test_printers_page_links_camera_only_when_configured(self):
        html = self.c.get("/printers").get_data(as_text=True)
        self.assertIn("/printers/1/camera", html)
        self.assertNotIn("/printers/2/camera", html)
        self.assertNotIn(CODE, html)
        page = self.c.get("/printers/1/camera").get_data(as_text=True)
        self.assertIn("/printers/1/camera.mjpg", page)
        self.assertNotIn(CODE, page)

    def test_status_says_why_there_is_no_video(self):
        def status():
            return self.c.get("/printers/1/camera.json").get_json()
        with mock.patch.object(app, "liveview_off", return_value=True):
            self.assertEqual(status(), {"live": False, "text": app.LIVEVIEW_OFF})
        with mock.patch.object(app, "liveview_off", return_value=False):
            self.assertIn("No live video", status()["text"])
            with mock.patch.object(app, "_streams", app.MAX_STREAMS):
                self.assertEqual(status()["text"], app.TOO_MANY_STREAMS)
            cam = mock.Mock(latest=lambda age: jpeg(1))
            with mock.patch.object(app.cameras, "peek", return_value=cam):
                self.assertEqual(status(), {"live": True, "text": None})


if __name__ == "__main__":
    unittest.main()
