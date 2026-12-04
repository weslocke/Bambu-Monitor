"""Bambu Monitor's own timelapse: when a picture is taken, which one is used, and the video made of them."""
import os
import shutil
import subprocess
import sys
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import testenv  # noqa: E402
import app  # noqa: E402
import mqtt_listener as ml  # noqa: E402
import recorder  # noqa: E402
import videos  # noqa: E402

CFG = {"id": 1, "ip": "192.0.2.1", "access_code": "x", "bambu_model": "p2s", "record_timelapse": 1}
FRAMES = os.path.join(os.path.dirname(app.UPLOAD_DIR), "frames-test")


def sig(value):
    return bytes([value]) * (recorder.SIG_W * recorder.SIG_H)


def simulate(layers, seconds):
    """Number of moments for a print with this many equal layers."""
    plan, n = recorder.Planner(), 0
    for s in range(seconds):
        n += plan.due(s, 1 + s * layers // seconds, layers, seconds - s)
    return n


class PlannerTest(unittest.TestCase):
    def test_length_follows_the_layers(self):
        self.assertEqual(simulate(900, 20000), 900)             # one per layer
        self.assertEqual(simulate(450, 20000), 450)
        self.assertAlmostEqual(simulate(40, 7200), 450, delta=25)   # few layers: pictures in between
        self.assertAlmostEqual(simulate(200, 3600), 450, delta=25)

    def test_short_print_is_limited_by_the_camera(self):
        self.assertLessEqual(simulate(10, 120), 120)

    def test_restart_keeps_the_rhythm(self):
        plan, n = recorder.Planner(taken=225), 0
        for s in range(3600, 7200):
            n += plan.due(s, 1 + s * 40 // 7200, 40, 7200 - s)
        self.assertAlmostEqual(n, 225, delta=25)


class ChoiceTest(unittest.TestCase):
    def test_spread_keeps_different_pictures(self):
        frames = [(str(v).encode(), sig(v)) for v in (10, 10, 10, 200, 10, 90)]
        self.assertEqual({f[1][0] for f in recorder.spread(frames, 3)}, {10, 200, 90})
        self.assertEqual(recorder.spread(frames, 6), frames)
        self.assertEqual(recorder.spread([(b"a", None), (b"b", None)], 1), [(b"b", None)])

    def test_steadiest(self):
        moments = [[sig(0), sig(100)], [sig(50), sig(101)], [sig(102), sig(7)]]
        self.assertEqual(recorder.steadiest(moments), [1, 1, 0])
        self.assertEqual(recorder.steadiest([[None], [None]]), [0, 0])
        self.assertEqual(recorder.steadiest([]), [])


class FakeSource:
    """Gives pictures until stopped; `progress` moves one layer on for every picture."""
    jpeg = b"jpeg"
    state = None

    def __init__(self, *_args):
        self.stopped = False

    def __iter__(self):
        while not self.stopped:
            self.state["layer"] += 1
            yield self.jpeg, sig(self.state["layer"] % 250)
            time.sleep(0.002)

    def stop(self):
        self.stopped = True


class RecorderTest(unittest.TestCase):
    def setUp(self):
        testenv.reset(uploads=True)
        shutil.rmtree(FRAMES, ignore_errors=True)
        with ml.connect_db(app.DB_PATH) as db:
            db.execute("INSERT INTO prints (id, name, status, printed_on) VALUES (7, 'Boat', 'printing', '2026-12-03')")
        self.state = {"print_id": 7, "state": "RUNNING", "stage": 0, "layer": 0, "total": 1000, "remaining_s": 600,
                      "liveview_off": False}
        source = type("Source", (FakeSource,), {"state": self.state})
        self.cfg = dict(CFG)
        tracker = types.SimpleNamespace(progress=lambda: dict(self.state))
        self.rec = recorder.Recorder(app.DB_PATH, app.UPLOAD_DIR, FRAMES, lambda: {1: tracker}, lambda: {1: self.cfg}, source)
        self.addCleanup(self.stop)

    def stop(self):
        for s in list(self.rec.sessions.values()):
            s.stop()
            s.thread.join(5)

    def pictures(self):
        return [n for n in recorder._names(os.path.join(FRAMES, "7")) if n.endswith(".jpg")]

    def wait(self, what):
        end = time.monotonic() + 5
        while not what():
            self.assertLess(time.monotonic(), end, "took too long")
            time.sleep(0.01)

    def end(self, status="succeeded"):
        self.state.update(print_id=None, state="FINISH")
        with ml.connect_db(app.DB_PATH) as db:
            db.execute("UPDATE prints SET status = ?", (status,))
        self.wait(lambda: (self.rec.follow(), not self.rec.sessions)[1])

    def test_from_print_to_video(self):
        self.rec.follow()
        self.rec.follow()   # one session, also when asked twice
        self.wait(lambda: len(self.pictures()) > 20)
        self.rec.finish()   # still printing: nothing happens
        self.assertTrue(self.pictures())
        self.assertEqual(self.rec.picture(1), b"jpeg")   # for the web page, without a connection of its own
        self.assertIsNone(self.rec.picture(2))
        self.end()

        def make(folder, dst):
            Path(dst).write_bytes(b"video")
            return len(recorder.choose(folder))
        with mock.patch.object(recorder, "make_video", make):
            self.rec.finish()
        self.assertEqual(os.listdir(FRAMES), [])
        with ml.connect_db(app.DB_PATH) as db:
            (f,) = db.execute("SELECT * FROM files").fetchall()
        self.assertEqual((f["print_id"], f["kind"], f["original_name"]), (7, videos.RECORDING, "Boat 2026-12-03.mp4"))

    def test_not_wanted(self):
        self.cfg["record_timelapse"] = 0
        self.rec.follow()
        self.assertEqual(self.rec.sessions, {})
        self.cfg.update(record_timelapse=1, bambu_model="other", camera_type="none")
        self.rec.follow()
        self.assertEqual(self.rec.sessions, {})

    def test_nothing_while_preparing_or_paused(self):
        s = recorder.Session(7, CFG, os.path.join(FRAMES, "7"), lambda: self.state)
        self.state.update(stage=2, layer=0)        # heating
        s.frame(b"j", sig(1))
        self.state.update(stage=0, layer=1)
        s.frame(b"j", sig(1))
        self.assertEqual(len(self.pictures()), 1)
        self.state.update(state="PAUSE", layer=2)
        s.frame(b"j", sig(1))
        self.assertEqual(len(self.pictures()), 1)

    def test_restart_continues(self):
        s = recorder.Session(7, CFG, os.path.join(FRAMES, "7"), lambda: self.state)
        for layer in (1, 2, 3):
            self.state["layer"] = layer
            s.frame(b"j", sig(layer))
        again = recorder.Session(7, CFG, os.path.join(FRAMES, "7"), lambda: self.state)
        self.assertEqual((again.next, again.begun), (3, True))
        self.state["layer"] = 4
        again.frame(b"j", sig(4))
        self.assertEqual(len(recorder.choose(os.path.join(FRAMES, "7"))), 4)

    def test_full_disk(self):
        s = recorder.Session(7, CFG, os.path.join(FRAMES, "7"), lambda: self.state)
        self.state["layer"] = 1
        with mock.patch.object(recorder.shutil, "disk_usage", return_value=types.SimpleNamespace(free=1)), \
                self.assertLogs("bambu_monitor.recorder", "WARNING"):
            s.frame(b"j", sig(1))
        self.assertEqual(self.pictures(), [])

    def test_deleted_print_leaves_nothing(self):
        self.rec.follow()
        self.wait(lambda: len(self.pictures()) > 3)
        with ml.connect_db(app.DB_PATH) as db:
            db.execute("DELETE FROM prints")
        self.state.update(print_id=None)
        self.wait(lambda: (self.rec.follow(), not self.rec.sessions)[1])
        self.rec.finish()
        self.assertEqual((os.listdir(FRAMES), os.listdir(app.UPLOAD_DIR)), ([], []))

    @unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
    def test_real_video(self):
        folder = os.path.join(FRAMES, "7")
        os.makedirs(folder)
        one = os.path.join(FRAMES, "one.jpg")
        subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=321x241", "-frames:v", "1", one],
                       check=True)
        for i in range(30):
            shutil.copy(one, os.path.join(folder, f"{i:06d}-0.jpg"))
            Path(folder, f"{i:06d}-0.sig").write_bytes(sig(i))
        dst = os.path.join(app.UPLOAD_DIR, "v.mp4")
        self.assertEqual(recorder.make_video(folder, dst), 30)
        seconds = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", dst],
                                       capture_output=True, text=True, check=True).stdout)
        self.assertAlmostEqual(seconds, 30 / recorder.FPS + recorder.HOLD_SECONDS, delta=0.2)
        self.assertTrue(videos.make_poster(app.UPLOAD_DIR, "v.mp4"))
        r = app.app.test_client().get("/thumb/600/v.mp4")
        self.assertEqual((r.status_code, r.mimetype), (200, "image/jpeg"))
        r.close()
        self.assertFalse([t for t in threading.enumerate() if t.name.startswith("recorder-7")])


class UpkeepTest(unittest.TestCase):
    def setUp(self):
        testenv.reset(uploads=True)
        with ml.connect_db(app.DB_PATH) as db:
            db.execute("INSERT INTO prints (id, name) VALUES (1, 'x')")
            db.execute("INSERT INTO files (print_id, kind, stored_name, original_name) "
                       "VALUES (1, 'timelapse', 'a.avi', 'mine.avi')")
        Path(app.UPLOAD_DIR, "a.avi").write_bytes(b"avi")

    def test_converts_once(self):
        calls = []

        def convert(_src, dst):
            calls.append(dst)
            Path(dst).write_bytes(b"mp4!")
            return True
        keep = videos.Upkeep(app.DB_PATH, app.UPLOAD_DIR, convert, poster=lambda *_a: calls.append("poster"))
        keep.run()
        keep.run()
        with ml.connect_db(app.DB_PATH) as db:
            f = db.execute("SELECT * FROM files").fetchone()
        self.assertEqual((f["original_name"], f["size"]), ("mine.mp4", 4))
        self.assertEqual([n for n in os.listdir(app.UPLOAD_DIR) if "." in n], [f["stored_name"]])
        self.assertEqual(len(calls), 2)

    def test_deleted_meanwhile(self):
        def convert(_src, dst):
            Path(dst).write_bytes(b"mp4!")
            with ml.connect_db(app.DB_PATH) as db:
                db.execute("DELETE FROM files")
            return True
        videos.Upkeep(app.DB_PATH, app.UPLOAD_DIR, convert, poster=lambda *_a: None).run()
        self.assertFalse([n for n in os.listdir(app.UPLOAD_DIR) if n.endswith(".mp4")])


if __name__ == "__main__":
    unittest.main()
