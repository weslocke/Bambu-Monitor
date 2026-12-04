"""Timelapses: which file belongs to which print, the download pass with a fake printer storage, and the
pages (video on the print, deleting it, settings, asking the listener to look now)."""
import ftplib
import hashlib
import io
import json
import os
import struct
import sys
import tempfile
import time
import unittest
import urllib.request
from datetime import datetime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import testenv  # noqa: E402
import app  # noqa: E402
import internal  # noqa: E402
import maintenance  # noqa: E402
import mqtt_listener as ml  # noqa: E402
import timelapse as tl  # noqa: E402
import videos  # noqa: E402
import uploads  # noqa: E402

TZ = maintenance.TZ
CFG = {"id": 1, "name": "Shop", "ip": "192.0.2.10", "serial": "S1", "access_code": "secret12"}


def at(hour, minute=0, day=23):
    return datetime(2026, 11, day, hour, minute, tzinfo=TZ)


def job(job_id, start, end):
    return tl.Job(job_id, f"job {job_id}", start.replace(tzinfo=None), end.replace(tzinfo=None))


class FakeCard:
    """The printer's storage: {folder: {name: bytes}}. `grow` makes a file bigger between two listings,
    `short` makes a download stop early."""

    def __init__(self):
        self.dirs = {tl.REMOTE_DIR: {}, f"{tl.REMOTE_DIR}/thumbnail": {}}
        self.sessions = 0
        self.grow = set()
        self.short = set()
        self.error = None

    def add(self, name, content=b"video"):
        self.dirs[tl.REMOTE_DIR][name] = content
        base = name.rsplit(".", 1)[0]
        self.dirs[f"{tl.REMOTE_DIR}/thumbnail"][f"{base}.jpg"] = b"jpg"

    def names(self, folder=tl.REMOTE_DIR):
        return sorted(self.dirs.get(folder, {}))

    def __call__(self, host, access_code):
        if self.error:
            raise self.error
        self.sessions += 1
        return FakeSession(self)


class FakeSession:
    def __init__(self, card):
        self.card = card

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        pass

    def list(self, directory):
        if directory not in self.card.dirs:
            raise ftplib.error_perm("550 Failed to change directory.")
        out = {n: len(c) for n, c in self.card.dirs[directory].items()}
        for name in self.card.grow & set(self.card.dirs[directory]):
            self.card.dirs[directory][name] += b"more"
        return out

    def fetch(self, directory, name, dest):
        content = self.card.dirs[directory][name]
        if name in self.card.short:
            content = content[:-1]
        with open(dest, "wb") as fh:
            fh.write(content)
        return len(content)

    def delete(self, directory, name):
        return self.card.dirs.get(directory, {}).pop(name, None) is not None


class FakeInside:
    """The printer's internal storage: {path: (bytes, task, time)}. `hands_out`: whether models may be read."""

    def __init__(self):
        self.files, self.sessions, self.error, self.hands_out = {}, 0, None, True

    def add(self, name, task="", content=b"video", when=0, folder="media/timelapse"):
        self.files[f"/userdata/{folder}/{name}"] = (content, task, when)

    def __call__(self, host, access_code):
        if self.error:
            raise self.error
        self.sessions += 1
        return self

    def close(self):
        pass

    def _in(self, folder):
        return {p.rsplit("/", 1)[-1]: internal.File(p, len(c), t or None, w)
                for p, (c, t, w) in self.files.items() if f"/{folder}/" in p}

    def timelapses(self):
        return self._in("timelapse")

    def models(self):
        return self._in("history"), self.hands_out

    def fetch(self, path, dest):
        with open(dest, "wb") as fh:
            return fh.write(self.files[path][0])

    def delete(self, path):
        return self.files.pop(path, None) is not None


class MatchTest(unittest.TestCase):
    def test_name_time(self):
        self.assertEqual(tl.name_time("video_2026-04-24_13-12-25.mp4"), datetime(2026, 4, 24, 13, 12, 25))
        self.assertIsNone(tl.name_time("video.mp4"))
        self.assertIsNone(tl.name_time("video_2026-13-40_13-12-25.mp4"))

    def test_listing(self):
        text = ("drwxr-xr-x 2 root root 4096 Nov 23 10:00 thumbnail\r\n"
                "-rw-r--r-- 1 root root 1234 Nov 23 10:00 video_2026-11-23_10-00-00.mp4\r\n"
                "-rw-r--r-- 1 root root 5 Nov 23 2025 with space.mp4\r\n"
                "total 12\r\n")
        self.assertEqual(tl.parse_listing(text), {"video_2026-11-23_10-00-00.mp4": 1234, "with space.mp4": 5})

    def test_only_plain_video_names(self):
        self.assertTrue(tl.is_video("video_2026-11-23_10-00-00.mp4"))
        self.assertTrue(tl.is_video("a.AVI"))
        for name in ("a.jpg", "../a.mp4", "a/b.mp4", ".hidden.mp4", "a\r\nDELE x.mp4", "mp4"):
            self.assertFalse(tl.is_video(name), name)

    def test_file_goes_to_the_print_whose_start_is_nearest(self):
        # two short prints right after each other: both windows contain both files
        jobs = [job(1, at(10, 0), at(10, 5)), job(2, at(10, 6), at(10, 20))]
        files = {"a.mp4": datetime(2026, 11, 23, 10, 0, 30), "b.mp4": datetime(2026, 11, 23, 10, 7, 10),
                 "old.mp4": datetime(2026, 11, 20, 9, 0, 0), "odd.mp4": None}
        found = tl.match(files, jobs)
        self.assertEqual({n: j.id for n, j in found.items()}, {"a.mp4": 1, "b.mp4": 2})

    def test_one_file_per_print(self):
        jobs = [job(1, at(10, 0), at(12, 0))]
        files = {"a.mp4": datetime(2026, 11, 23, 10, 2), "b.mp4": datetime(2026, 11, 23, 11, 0)}
        self.assertEqual(list(tl.match(files, jobs)), ["a.mp4"])

    def test_clock_shift(self):
        jobs = [job(1, at(16, 0), at(17, 0))]
        # printer in New York, Bambu Monitor in Brussels: the file is named six hours earlier (plus 4 min preparation)
        files = {"a.mp4": datetime(2026, 11, 23, 10, 4)}
        shift = tl.clock_shift(files, jobs)
        self.assertEqual(shift, timedelta(hours=-6))
        self.assertEqual(list(tl.match(files, jobs, shift)), ["a.mp4"])
        self.assertIsNone(tl.clock_shift({"a.mp4": datetime(2026, 11, 23, 16, 4)}, jobs))   # the clocks agree
        self.assertIsNone(tl.clock_shift({"a.mp4": datetime(2020, 1, 1)}, jobs))            # not a time zone
        self.assertIsNone(tl.clock_shift({}, jobs))


class Base(unittest.TestCase):
    def setUp(self):
        testenv.reset(uploads=True)
        os.makedirs(app.UPLOAD_DIR, exist_ok=True)
        self.now = at(12, 0)
        self.card = FakeCard()
        self.inside = FakeInside()
        self.busy = False
        self.slept = []
        self.syncer = tl.Syncer(app.DB_PATH, app.UPLOAD_DIR, printing=lambda _pid: self.busy, storage=self.card, inside=self.inside,
                                clock=lambda: self.now, sleep=self.slept.append)
        self.upkeep = videos.Upkeep(app.DB_PATH, app.UPLOAD_DIR, convert=lambda src, dst: False,
                                    poster=lambda *a: False)
        with ml.connect_db(app.DB_PATH) as db:
            db.execute("INSERT INTO printers (id, name, ip, serial, access_code, mqtt_enabled) "
                       "VALUES (1, 'Shop', '192.0.2.10', 'S1', 'secret12', 1)")

    def add_print(self, print_id, start, end, status="succeeded"):
        with ml.connect_db(app.DB_PATH) as db:
            db.execute("INSERT INTO prints (id, name, status, printer_id, started_at, finished_at, source) "
                       "VALUES (?, ?, ?, 1, ?, ?, 'mqtt')",
                       (print_id, f"Part {print_id}", status, start.isoformat(), end and end.isoformat()))

    def rows(self, sql):
        with ml.connect_db(app.DB_PATH) as db:
            return [dict(r) for r in db.execute(sql)]

    def videos(self):
        return self.rows("SELECT * FROM files WHERE kind = 'timelapse' ORDER BY id")

    def stored(self):
        return sorted(n for n in os.listdir(app.UPLOAD_DIR) if os.path.isfile(os.path.join(app.UPLOAD_DIR, n)))

    def baseline(self):
        """A first, idle look at the printer: what is on it now is the backlog."""
        self.syncer.sync_printer(CFG)

    def set(self, **values):
        with ml.connect_db(app.DB_PATH) as db:
            tl.notify.save_settings(db, values)


class SyncTest(Base):
    def test_first_look_skips_what_is_already_on_the_printer(self):
        self.card.add("video_2026-11-01_08-00-00.mp4")
        self.card.add("video_2026-11-02_08-00-00.mp4")
        self.assertFalse(self.syncer.sync_printer(CFG))
        self.assertEqual(self.videos(), [])
        self.assertEqual([r["state"] for r in self.rows("SELECT state FROM timelapses")], ["ignored", "ignored"])
        self.assertEqual(self.card.sessions, 1)
        self.syncer.sync_printer(CFG)   # nothing waiting any more: the printer is left alone
        self.assertEqual(self.card.sessions, 1)
        self.assertEqual(len(self.card.names()), 2)   # and nothing was deleted from it

    def test_video_is_attached_to_its_print(self):
        self.baseline()
        self.add_print(1, at(10, 0), at(11, 30))
        self.card.add("video_2026-11-23_10-03-12.mp4", b"x" * 500)
        self.assertFalse(self.syncer.sync_printer(CFG))
        (video,) = self.videos()
        self.assertEqual((video["print_id"], video["original_name"], video["size"]),
                         (1, "video_2026-11-23_10-03-12.mp4", 500))
        self.assertTrue(video["stored_name"].endswith(".mp4"))
        with open(os.path.join(app.UPLOAD_DIR, video["stored_name"]), "rb") as fh:
            self.assertEqual(fh.read(), b"x" * 500)
        self.assertEqual(self.slept, [tl.SETTLE_SECONDS])
        self.assertEqual(self.card.names(), ["video_2026-11-23_10-03-12.mp4"])   # kept on the printer by default
        with ml.connect_db(app.DB_PATH) as db:
            status = tl.load_status(db, 1)
        self.assertTrue(status["ok"])
        self.assertIn("1 timelapse saved", status["text"])
        sessions = self.card.sessions
        self.assertFalse(self.syncer.sync_printer(CFG))
        self.assertEqual(self.card.sessions, sessions)

    def test_first_look_after_a_print_still_finds_its_video(self):
        self.card.add("video_2026-11-01_08-00-00.mp4")
        self.add_print(1, at(10, 0), at(11, 30))
        self.card.add("video_2026-11-23_10-03-12.mp4")
        self.syncer.sync_printer(CFG)
        self.assertEqual([v["original_name"] for v in self.videos()], ["video_2026-11-23_10-03-12.mp4"])

    def test_file_that_is_still_being_written_waits(self):
        self.baseline()
        self.add_print(1, at(10, 0), at(11, 30))
        self.card.add("video_2026-11-23_10-03-12.mp4")
        self.card.grow = {"video_2026-11-23_10-03-12.mp4"}
        self.assertTrue(self.syncer.sync_printer(CFG))
        self.assertEqual(self.videos(), [])
        self.assertEqual(self.rows("SELECT * FROM timelapses"), [])
        self.card.grow = set()
        self.assertFalse(self.syncer.sync_printer(CFG))
        self.assertEqual(len(self.videos()), 1)

    def test_incomplete_download_is_thrown_away(self):
        self.baseline()
        self.add_print(1, at(10, 0), at(11, 30))
        self.card.add("video_2026-11-23_10-03-12.mp4")
        self.card.short = {"video_2026-11-23_10-03-12.mp4"}
        self.set(timelapse_delete_remote="1")
        self.assertTrue(self.syncer.sync_printer(CFG))
        self.assertEqual(self.videos(), [])
        self.assertEqual(self.stored(), [])
        self.assertEqual(self.card.names(), ["video_2026-11-23_10-03-12.mp4"])   # never deleted unverified
        self.card.short = set()
        self.syncer.sync_printer(CFG)
        self.assertEqual(len(self.videos()), 1)

    def test_delete_from_printer_only_when_asked_and_only_what_was_stored(self):
        self.baseline()
        self.card.add("video_2026-11-22_09-00-00.mp4")   # of a print Bambu Monitor does not know
        self.add_print(1, at(10, 0), at(11, 30))
        self.card.add("video_2026-11-23_10-03-12.mp4")
        self.set(timelapse_delete_remote="1")
        self.syncer.sync_printer(CFG)
        self.assertEqual(len(self.videos()), 1)
        self.assertEqual(self.card.names(), ["video_2026-11-22_09-00-00.mp4"])
        self.assertEqual(self.card.names(f"{tl.REMOTE_DIR}/thumbnail"), ["video_2026-11-22_09-00-00.jpg"])

    def test_switched_off(self):
        self.add_print(1, at(10, 0), at(11, 30))
        self.card.add("video_2026-11-23_10-03-12.mp4")
        self.set(timelapse_enabled="0")
        self.assertFalse(self.syncer.sync_printer(CFG))
        self.assertEqual(self.card.sessions, 0)

    def test_deleted_video_is_not_fetched_again(self):
        self.baseline()
        self.add_print(1, at(10, 0), at(11, 30))
        self.card.add("video_2026-11-23_10-03-12.mp4")
        self.syncer.sync_printer(CFG)
        (video,) = self.videos()
        c = app.app.test_client()
        r = c.post(f"/file/{video['id']}/delete")
        self.assertEqual(r.status_code, 302)
        self.assertTrue(r.headers["Location"].endswith("/print/1#timelapse"))
        self.assertEqual(self.stored(), [])
        self.assertEqual(self.rows("SELECT id FROM prints"), [{"id": 1}])   # the print stays
        self.assertFalse(self.syncer.sync_printer(CFG))
        self.assertEqual(self.videos(), [])
        self.assertIn("The printer's own timelapse of this print was deleted.", c.get("/print/1").get_data(as_text=True))

    def test_deleting_the_print_deletes_its_video_for_good(self):
        self.baseline()
        self.add_print(1, at(10, 0), at(11, 30))
        self.card.add("video_2026-11-23_10-03-12.mp4")
        self.syncer.sync_printer(CFG)
        self.assertEqual(len(self.stored()), 1)
        self.assertEqual(app.app.test_client().post("/print/1/delete").status_code, 302)
        self.assertEqual(self.stored(), [])
        self.assertEqual(self.rows("SELECT print_id, state FROM timelapses WHERE state = 'downloaded'"),
                         [{"print_id": None, "state": "downloaded"}])
        self.add_print(2, at(11, 40), at(11, 50))   # a later print without a recording does not get it either
        self.syncer.sync_printer(CFG)
        self.assertEqual(self.videos(), [])

    def test_print_deleted_during_the_download(self):
        self.baseline()
        self.add_print(1, at(10, 0), at(11, 30))
        self.card.add("video_2026-11-23_10-03-12.mp4")

        def gone(seconds):
            with ml.connect_db(app.DB_PATH) as db:
                db.execute("DELETE FROM prints WHERE id = 1")
        self.syncer.sleep = gone
        self.syncer.sync_printer(CFG)
        self.assertEqual(self.stored(), [])
        self.assertEqual([r["state"] for r in self.rows("SELECT state FROM timelapses")], ["ignored"])

    def test_repeated_prints_each_get_their_own_video(self):
        self.baseline()
        self.add_print(1, at(9, 0), at(9, 40))
        self.add_print(2, at(9, 45), at(10, 25))
        self.add_print(3, at(10, 30), at(11, 10), status="failed")
        for name in ("video_2026-11-23_09-02-00.mp4", "video_2026-11-23_09-47-30.mp4", "video_2026-11-23_10-33-00.mp4"):
            self.card.add(name, name.encode())
        self.syncer.sync_printer(CFG)
        self.assertEqual({v["print_id"]: v["original_name"] for v in self.videos()},
                         {1: "video_2026-11-23_09-02-00.mp4", 2: "video_2026-11-23_09-47-30.mp4",
                          3: "video_2026-11-23_10-33-00.mp4"})

    def test_running_print_keeps_its_file_for_later(self):
        self.baseline()
        self.add_print(1, at(10, 0), at(11, 0))
        self.card.add("video_2026-11-23_10-03-12.mp4")
        self.card.add("video_2026-11-23_11-20-00.mp4")   # of the print that is running now
        self.busy = True
        self.syncer.sync_printer(CFG)
        self.assertEqual([v["print_id"] for v in self.videos()], [1])
        self.assertEqual(len(self.rows("SELECT * FROM timelapses")), 1)   # the other one is not written off
        self.busy = False
        self.add_print(2, at(11, 15), at(11, 50))
        self.syncer.sync_printer(CFG)
        self.assertEqual([v["print_id"] for v in self.videos()], [1, 2])

    def test_printer_in_another_time_zone(self):
        self.baseline()
        self.add_print(1, at(8, 0), at(9, 0))
        self.add_print(2, at(10, 0), at(11, 30))
        self.card.add("video_2026-11-23_02-02-00.mp4")   # six hours behind BAMBU_MONITOR_TZ
        self.card.add("video_2026-11-23_04-03-12.mp4")
        self.syncer.sync_printer(CFG)
        self.assertEqual({v["print_id"]: v["original_name"] for v in self.videos()},
                         {1: "video_2026-11-23_02-02-00.mp4", 2: "video_2026-11-23_04-03-12.mp4"})

    def test_printer_names_the_file(self):
        self.baseline()
        self.add_print(1, at(10, 0), at(11, 30))
        self.add_print(2, at(11, 35), at(11, 40))
        with ml.connect_db(app.DB_PATH) as db:
            db.execute("UPDATE prints SET timelapse_file = 'video_2026-11-24_00-36-00.mp4' WHERE id = 2")
        self.card.add("video_2026-11-24_00-36-00.mp4")   # its clock is 13 hours ahead
        self.syncer.sync_printer(CFG)
        self.assertEqual([v["print_id"] for v in self.videos()], [2])

    def test_clock_difference_is_remembered(self):
        self.baseline()
        self.add_print(1, at(8, 0), at(9, 0))
        self.card.add("video_2026-11-23_21-08-00.mp4")
        self.syncer.sync_printer(CFG)
        with ml.connect_db(app.DB_PATH) as db:
            self.assertEqual(tl.learned_shift(db, 1), timedelta(hours=13))
        self.add_print(2, at(10, 0), at(11, 0))
        self.card.add("video_2026-11-23_23-05-00.mp4")
        self.busy = True                                  # no guessing now
        self.syncer.sync_printer(CFG)
        self.assertEqual([v["print_id"] for v in self.videos()], [1, 2])

    def test_video_of_days_ago_is_not_attached(self):
        self.baseline()
        self.add_print(1, at(10, 0), at(11, 30))
        self.card.add("video_2026-11-20_10-03-12.mp4")    # of a print the listener missed
        self.syncer.sync_printer(CFG)
        self.assertEqual(self.videos(), [])

    def test_running_print_does_not_lose_its_video_to_the_previous_one(self):
        self.baseline()
        self.add_print(1, at(11, 30), at(11, 40), status="failed")
        self.add_print(2, at(11, 42), None, status="printing")
        self.card.add("video_2026-11-23_11-43-00.mp4")
        self.busy = True
        self.syncer.sync_printer(CFG)
        self.assertEqual(self.videos(), [])

    def test_skipped_file_can_still_be_asked_for(self):
        self.add_print(1, at(10, 0), at(11, 30))
        self.card.add("video_2026-11-23_04-03-12.mp4")    # six hours off; the first look does not guess
        self.syncer.sync_printer(CFG)
        self.assertEqual([r["state"] for r in self.rows("SELECT state FROM timelapses")], ["ignored"])
        with mock.patch.object(tl, "learned_shift", return_value=timedelta(hours=-6)):
            self.syncer.sync_printer(CFG)
            self.assertEqual(self.videos(), [])
            self.syncer.sync_printer(CFG, forced={1})
        self.assertEqual([v["print_id"] for v in self.videos()], [1])
        self.assertEqual(self.rows("SELECT state, print_id FROM timelapses"), [{"state": "downloaded", "print_id": 1}])

    def test_printer_says_it_recorded_nothing(self):
        self.baseline()
        self.add_print(1, at(9, 0), at(10, 30))
        self.assertTrue(self.syncer.sync_printer(CFG))
        with ml.connect_db(app.DB_PATH) as db:
            db.execute("UPDATE prints SET timelapse_on = 0")
        self.assertFalse(self.syncer.sync_printer(CFG))

    def test_printer_without_a_clock(self):
        self.baseline()
        self.add_print(1, at(10, 0), at(11, 30))
        self.card.add("video_2000-01-01_00-12-00.mp4")
        self.syncer.sync_printer(CFG)
        self.assertEqual([v["print_id"] for v in self.videos()], [1])

    def test_old_print_is_left_alone_unless_asked_for(self):
        self.baseline()
        self.add_print(1, at(10, 0, day=10), at(11, 0, day=10))
        self.card.add("video_2026-11-10_10-03-00.mp4")
        self.assertFalse(self.syncer.sync_printer(CFG))
        self.assertEqual(self.card.sessions, 1)   # only the first look
        self.assertFalse(self.syncer.sync_printer(CFG, forced={1}))
        self.assertEqual([v["print_id"] for v in self.videos()], [1])

    def test_no_recording(self):
        self.baseline()
        self.add_print(1, at(10, 0), at(11, 30))
        self.assertTrue(self.syncer.sync_printer(CFG))   # come back: it may still appear
        with ml.connect_db(app.DB_PATH) as db:
            self.assertIn("No timelapse", tl.load_status(db, 1)["text"])
        self.now += tl.LOOKBACK + timedelta(hours=1)
        self.assertFalse(self.syncer.sync_printer(CFG))   # too old now: give up

    def test_printer_without_a_timelapse_folder(self):
        del self.card.dirs[tl.REMOTE_DIR]
        self.assertFalse(self.syncer.sync_printer(CFG))
        self.assertEqual(self.rows("SELECT value FROM settings WHERE key = 'timelapse_baseline_1'"), [{"value": "1"}])

    def test_unreachable_printer_and_wrong_code(self):
        self.add_print(1, at(10, 0), at(11, 30))
        self.card.error = OSError("connect to secret12@192.0.2.10 timed out")
        with self.assertLogs("bambu_monitor.timelapse", "WARNING") as logs:
            self.assertTrue(self.syncer.sync_printer(CFG))
        self.assertNotIn("secret12", "".join(logs.output))
        with ml.connect_db(app.DB_PATH) as db:
            status = tl.load_status(db, 1)
        self.assertFalse(status["ok"])
        self.assertNotIn("secret12", status["text"])
        self.card.error = ftplib.error_perm("530 Login incorrect.")
        with self.assertLogs("bambu_monitor.timelapse", "WARNING"):
            self.assertTrue(self.syncer.sync_printer(CFG))
        with ml.connect_db(app.DB_PATH) as db:
            self.assertIn("access code", tl.load_status(db, 1)["text"])

    def test_other_format_is_converted_to_mp4(self):
        def convert(src, dst):
            with open(src, "rb") as a, open(dst, "wb") as b:
                b.write(b"mp4:" + a.read())
            return True
        self.upkeep.convert = convert
        self.baseline()
        self.add_print(1, at(10, 0), at(11, 30))
        self.card.add("video_2026-11-23_10-03-12.avi", b"avi")
        self.syncer.sync_printer(CFG)
        self.upkeep.run()
        (video,) = self.videos()
        self.assertTrue(video["stored_name"].endswith(".mp4"))
        self.assertEqual((video["size"], video["original_name"]), (7, "video_2026-11-23_10-03-12.mp4"))
        self.assertEqual(self.stored(), [video["stored_name"]])

    def test_failed_conversion_keeps_the_original(self):
        self.baseline()
        self.add_print(1, at(10, 0), at(11, 30))
        self.card.add("video_2026-11-23_10-03-12.avi", b"avi")
        self.syncer.sync_printer(CFG)
        self.upkeep.run()
        (video,) = self.videos()
        self.assertTrue(video["stored_name"].endswith(".avi"))
        html = app.app.test_client().get("/print/1").get_data(as_text=True)
        self.assertIn("does not play in a browser", html)
        self.assertNotIn("<video", html)

    def test_partial_downloads_of_a_stopped_listener_are_removed(self):
        for name in ("abc.mp4.part", "keep.mp4", "keep.jpg"):
            with open(os.path.join(app.UPLOAD_DIR, name), "wb") as fh:
                fh.write(b"x")
        self.syncer.clean_partials()
        self.assertEqual(self.stored(), ["keep.jpg", "keep.mp4"])


class InternalStorageTest(Base):
    def task(self, print_id, task):
        with ml.connect_db(app.DB_PATH) as db:
            db.execute("UPDATE prints SET task_id = ? WHERE id = ?", (task, print_id))

    def models(self):
        return self.rows("SELECT print_id, original_name FROM files WHERE kind = 'model' ORDER BY id")

    def test_video_goes_to_the_print_with_its_number(self):
        self.baseline()
        self.add_print(1, at(8, 0), at(9, 0))
        self.add_print(2, at(10, 0), at(11, 0))
        self.task(1, "71")
        self.task(2, "72")
        self.inside.add("video_2026-11-24_23-00-00_main.mp4", "71", b"one")   # times that fit neither print
        self.inside.add("video_2026-11-24_22-00-00_main.mp4", "72", b"two!")
        self.inside.add("video_2026-11-23_10-02-00_main.mp4", "99")           # fits print 2, but is of another print
        self.set(timelapse_delete_remote="1")
        self.assertFalse(self.syncer.sync_printer(CFG))
        self.assertEqual([(v["print_id"], v["size"]) for v in self.videos()], [(2, 4), (1, 3)])
        self.assertEqual([p.rsplit("/", 1)[-1] for p in self.inside.files], ["video_2026-11-23_10-02-00_main.mp4"])

    def test_stick_and_internal_storage_together(self):
        self.baseline()
        self.add_print(1, at(8, 0), at(9, 0))
        self.add_print(2, at(10, 0), at(11, 0))
        self.task(1, "71")
        self.inside.add("video_2026-11-23_08-02-00.mp4", "71")
        self.card.add("video_2026-11-23_10-02-00.mp4")
        self.syncer.sync_printer(CFG)
        self.assertEqual(sorted(v["print_id"] for v in self.videos()), [1, 2])

    def test_no_stick_in_the_printer(self):
        del self.card.dirs[tl.REMOTE_DIR]
        self.baseline()
        self.add_print(1, at(10, 0), at(11, 0))
        self.inside.add("video_2026-11-23_10-02-00.mp4")   # a LAN print has no number: matched by time
        self.syncer.sync_printer(CFG)
        self.assertEqual([v["print_id"] for v in self.videos()], [1])

    def test_trouble_with_the_internal_storage_does_not_stop_the_stick(self):
        self.baseline()
        self.add_print(1, at(10, 0), at(11, 0))
        self.card.add("video_2026-11-23_10-02-00.mp4")
        with mock.patch.object(self.inside, "timelapses", side_effect=internal.Error("no")):
            self.syncer.sync_printer(CFG)
        self.assertEqual(len(self.videos()), 1)
        self.add_print(2, at(11, 5), at(11, 50))
        self.card.add("video_2026-11-23_11-06-00.mp4")
        self.inside.error = ConnectionRefusedError("refused")
        self.syncer.sync_printer(CFG)
        self.assertEqual(len(self.videos()), 2)

    def test_camera_port_of_older_models_is_left_alone(self):
        self.add_print(1, at(10, 0), at(11, 0))
        self.syncer.sync_printer({**CFG, "bambu_model": "p1s"})
        self.syncer.sync_models({**CFG, "bambu_model": "p1s"})
        self.assertEqual(self.inside.sessions, 0)

    def test_model_file_is_attached_once(self):
        self.add_print(1, at(10, 0), at(11, 0))
        self.inside.add("Part 1.gcode.3mf", content=b"3mf", when=at(10, 1).timestamp(), folder="model/history")
        self.assertEqual(self.syncer.sync_models(CFG), 1)
        self.assertEqual([tuple(m.values()) for m in self.models()], [(1, "Part 1.gcode.3mf")])
        with ml.connect_db(app.DB_PATH) as db:
            db.execute("DELETE FROM files")
        self.assertEqual(self.syncer.sync_models(CFG), 0)   # deleted here: not fetched again
        self.assertEqual(self.inside.sessions, 1)

    def test_newer_file_of_the_same_name_is_not_attached(self):
        self.add_print(1, at(8, 0), at(9, 0))
        self.inside.add("Part 1.gcode.3mf", when=at(11, 0).timestamp(), folder="model/history")
        self.assertEqual(self.syncer.sync_models(CFG), 0)
        self.assertEqual(self.models(), [])

    def test_model_files_not_handed_out_or_switched_off(self):
        self.add_print(1, at(10, 0), at(11, 0))
        self.inside.add("Part 1.gcode.3mf", when=1, folder="model/history")
        self.set(models_enabled="0")
        self.syncer.sync_models(CFG)
        self.assertEqual(self.inside.sessions, 0)
        self.set(models_enabled="1")
        self.inside.error = TimeoutError("off")
        self.syncer.sync_models(CFG)                      # unreachable: tried again later
        self.inside.error, self.inside.hands_out = None, False
        self.syncer.sync_models(CFG)
        self.syncer.sync_models(CFG)
        self.assertEqual((self.inside.sessions, self.models()), (1, []))


    def test_running_print_gets_its_file_or_is_looked_up_again(self):
        self.add_print(1, at(11, 30), None, status="printing")
        self.assertEqual(self.syncer.sync_models(CFG), 0)   # not there yet
        self.inside.add("Part 1.gcode.3mf", when=at(11, 29).timestamp(), folder="model/history")
        self.assertEqual(self.syncer.sync_models(CFG), 1)
        with ml.connect_db(app.DB_PATH) as db:
            db.execute("DELETE FROM files")
        self.assertEqual(self.syncer.sync_models(CFG), 0)

    def test_copy_on_the_stick_when_the_printer_refuses(self):
        self.inside.hands_out = False
        self.add_print(1, at(11, 30), None, status="printing")
        self.inside.add("Part 1.gcode.3mf", content=b"new file", when=at(11, 29).timestamp(), folder="model/history")
        self.assertEqual(self.syncer.sync_models(CFG), 0)   # no such folder on the stick
        self.card.dirs[tl.MODEL_DIR] = {"Part 1.gcode.3mf": b"older"}
        self.assertEqual(self.syncer.sync_models(CFG), 0)   # left from an earlier print with the same name
        self.card.dirs[tl.MODEL_DIR] = {"Part 1.gcode.3mf": b"new file"}
        self.assertEqual(self.syncer.sync_models(CFG), 1)
        self.assertEqual([tuple(m.values()) for m in self.models()], [(1, "Part 1.gcode.3mf")])
        self.assertIn("Part 1.gcode.3mf", self.card.dirs[tl.MODEL_DIR])


class ProtocolTest(unittest.TestCase):
    """internal.Storage against a printer that answers from a script."""

    def session(self, *answers):
        st = internal.Storage.__new__(internal.Storage)
        st.count = st.sequence = 0
        wire = b"".join(struct.pack("<IIII", len(a), 0x0002013F, 0, 0) + a for a in answers)
        st.sock = mock.Mock(recv=io.BytesIO(wire).read)
        return st

    @staticmethod
    def answer(command, result, reply=None, sequence=1, data=None):
        head = json.dumps({"cmdtype": command, "sequence": sequence, "result": result, "reply": reply or {}}).encode()
        return head if data is None else head + b"\n\n" + data

    def test_list(self):
        files = [{"name": "ü.mp4", "path": "/userdata/media/timelapse/ü.mp4", "size": 5, "time": 7, "subtask_id": "9"},
                 {"name": "b.mp4", "path": "/userdata/media/timelapse/b.mp4", "size": 6, "subtask_id": "0"},
                 {"name": "stick.mp4", "path": "/media/usb0/timelapse/stick.mp4", "size": 6}, {"name": "broken"}, 3]
        st = self.session(self.answer(256, 0, sequence=0), self.answer(1, 0, {"file_lists": files}))
        self.assertEqual(st.timelapses(), {"ü.mp4": internal.File("/userdata/media/timelapse/ü.mp4", 5, "9", 7),
                                           "b.mp4": internal.File("/userdata/media/timelapse/b.mp4", 6, None, 0)})
        self.assertEqual(self.session(self.answer(1, 17)).timelapses(), {})
        with self.assertRaises(internal.Error):
            self.session(self.answer(1, 2)).timelapses()

    def test_whether_models_are_handed_out(self):
        for reply, direct in (({"storage": ["emmc"]}, False), ({"allow_internal_model_download": True}, True)):
            st = self.session(self.answer(7, 0, reply), self.answer(1, 0, {"file_lists": []}, sequence=2))
            self.assertEqual(st.models(), ({}, direct))

    def test_download(self):
        good = hashlib.md5(b"one\n\ntwo").hexdigest()
        with tempfile.TemporaryDirectory() as folder:
            dest = os.path.join(folder, "x")
            for md5, ok in ((good, True), ("0" * 32, False)):
                st = self.session(self.answer(4, 1, data=b"one\n\n"), self.answer(4, 0, {"file_md5": md5}, data=b"two"))
                if ok:
                    self.assertEqual(st.fetch("/userdata/x", dest), 8)
                    with open(dest, "rb") as fh:
                        self.assertEqual(fh.read(), b"one\n\ntwo")
                else:
                    self.assertRaises(internal.Error, st.fetch, "/userdata/x", dest)
            self.assertRaises(internal.Error, self.session(self.answer(4, 2)).fetch, "/userdata/x", dest)
            self.assertRaises(OSError, self.session(self.answer(4, 1, data=b"half")).fetch, "/userdata/x", dest)


class ScheduleTest(Base):
    def setUp(self):
        super().setUp()
        self.looks = []
        self.again = True
        self.syncer.sync_printer = lambda cfg, forced=(): (self.looks.append((cfg["id"], set(forced))), self.again)[1]

    def due(self, pid=1):
        return self.syncer.plan[pid]["due"]

    def test_first_look_after_start_then_hourly(self):
        t0 = time.monotonic()
        self.syncer.set_printers({1: CFG})
        self.assertAlmostEqual(self.due() - t0, tl.FIRST_LOOK_SECONDS, delta=2)
        self.assertEqual(self.syncer.run_due(now=t0), [])
        self.assertEqual(self.syncer.run_due(now=self.due()), [1])
        self.assertAlmostEqual(self.due() - time.monotonic(), tl.SWEEP_SECONDS, delta=2)
        self.syncer.set_printers({1: CFG})   # re-reading the printers does not reset the plan
        self.assertAlmostEqual(self.due() - time.monotonic(), tl.SWEEP_SECONDS, delta=2)

    def test_after_a_print_at_growing_intervals_until_done(self):
        self.syncer.set_printers({1: CFG})
        self.syncer.run_due(now=self.due())
        self.assertTrue(self.syncer.nudge(1))
        delays = []
        for _ in range(len(tl.RETRY_SECONDS) + 1):
            delays.append(round(self.due() - time.monotonic()))
            self.syncer.run_due(now=self.due())
        self.assertEqual(delays, [*tl.RETRY_SECONDS, tl.SWEEP_SECONDS])
        self.again = False
        self.syncer.run_due(now=self.due())
        self.assertIsNone(self.due())
        self.assertEqual(self.syncer.run_due(now=time.monotonic() + 10 ** 6), [])

    def test_asked_for_by_hand(self):
        self.syncer.set_printers({1: CFG})
        self.assertTrue(self.syncer.nudge(1, delay=0, print_id=7))
        self.syncer.run_due(now=time.monotonic() + 1)
        self.assertEqual(self.looks, [(1, {7})])
        self.assertEqual(self.syncer.plan[1]["forced"], set())
        self.assertFalse(self.syncer.nudge(2, delay=0))   # not a printer with a live connection
        self.assertEqual(self.syncer.run_due(now=time.monotonic() + 1), [])

    def test_request_during_a_look_is_kept(self):
        self.syncer.set_printers({1: CFG})

        def look(cfg, forced=()):
            self.looks.append(set(forced))
            if len(self.looks) == 1:
                self.syncer.nudge(1, delay=0, print_id=7)
            return False
        self.syncer.sync_printer = look
        self.syncer.run_due(now=self.due())
        self.syncer.run_due(now=time.monotonic() + 1)
        self.assertEqual(self.looks, [set(), {7}])

    def test_removed_printer(self):
        self.syncer.set_printers({1: CFG})
        self.syncer.set_printers({})
        self.assertEqual(self.syncer.plan, {})

    def test_error_in_one_look_does_not_stop_the_rest(self):
        self.syncer.set_printers({1: CFG, 2: {**CFG, "id": 2}})

        def look(cfg, forced=()):
            self.looks.append(cfg["id"])
            if cfg["id"] == 1:
                raise RuntimeError("boom")
            return False
        self.syncer.sync_printer = look
        with self.assertLogs("bambu_monitor.timelapse", "ERROR"):
            self.syncer.run_due(now=time.monotonic() + tl.FIRST_LOOK_SECONDS + 1)
        self.assertEqual(self.looks, [1, 2])
        self.assertIsNotNone(self.due(1))


class ListenerTest(Base):
    def test_end_of_a_print_plans_a_look(self):
        sup = ml.Supervisor(app.DB_PATH)
        with mock.patch.object(ml.PrinterConnection, "start"):
            sup.sync()
        self.assertIn(1, sup.timelapses.plan)
        tracker = sup.trackers[1]
        tracker.snapshotter = None
        self.assertTrue(sup.printing(1))   # not heard from yet: it may be printing
        tracker.connected = True
        tracker.handle({"print": {"gcode_state": "RUNNING", "task_id": "5", "subtask_name": "Part"}})
        self.assertTrue(sup.printing(1))
        sup.timelapses.plan[1]["due"] = None
        tracker.handle({"print": {"gcode_state": "FINISH"}})
        self.assertFalse(sup.printing(1))
        self.assertAlmostEqual(sup.timelapses.plan[1]["due"] - time.monotonic(), tl.RETRY_SECONDS[0], delta=2)

    def test_look_now_over_http(self):
        sup = ml.Supervisor(app.DB_PATH)
        sup.timelapses.set_printers({1: CFG})
        server = ml.serve_live(sup, "127.0.0.1", 0)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}"

        def post(path):
            with urllib.request.urlopen(urllib.request.Request(base + path, data=b"", method="POST"), timeout=5) as r:
                return json.loads(r.read())
        self.assertEqual(post("/timelapse?printer=1&print=9"), {"planned": True})
        self.assertEqual(sup.timelapses.plan[1]["forced"], {9})
        self.assertLessEqual(sup.timelapses.plan[1]["due"], time.monotonic())
        self.assertEqual(post("/timelapse?printer=2"), {"planned": False})
        for path in ("/timelapse", "/timelapse?printer=x", "/live?printer=1"):
            with self.assertRaises(urllib.error.HTTPError) as err:
                post(path)
            err.exception.close()
            self.assertEqual(err.exception.code, 404)


class PagesTest(Base):
    def setUp(self):
        super().setUp()
        self.c = app.app.test_client()
        self.baseline()
        self.add_print(1, at(10, 0), at(11, 30))

    def page(self, url="/print/1"):
        r = self.c.get(url)
        self.assertEqual(r.status_code, 200)
        return r.get_data(as_text=True)

    def test_print_without_a_video_offers_to_look(self):
        self.syncer.sync_printer(CFG)
        html = self.page()
        self.assertIn('id="timelapse"', html)
        self.assertIn("No timelapse from the printer is stored for this print", html)
        self.assertIn("Last look on the printer", html)
        self.assertIn('action="/print/1/timelapse"', html)
        self.assertNotIn("Has a timelapse video", self.page("/"))

    def test_video_on_the_print_and_in_the_overview(self):
        self.card.add("video_2026-11-23_10-03-12.mp4", b"0123456789")
        self.syncer.sync_printer(CFG)
        (video,) = self.videos()
        html = self.page()
        self.assertIn(f'<video controls preload="metadata" playsinline poster="/thumb/600/{video["stored_name"]}" '
                      f'src="/uploads/{video["stored_name"]}"', html)
        self.assertIn(f'action="/file/{video["id"]}/delete"', html)
        self.assertIn("Delete video", html)
        self.assertNotIn("Look on the printer now", html)
        self.assertIn("Has a timelapse video", self.page("/"))
        # the video is not a photo: it is never in the gallery
        self.assertNotIn(f'<img src="/thumb/1600/{video["stored_name"]}', html)
        r = self.c.get(f"/uploads/{video['stored_name']}", headers={"Range": "bytes=2-5"})   # seeking
        self.assertEqual((r.status_code, r.data), (206, b"2345"))
        self.assertEqual(r.mimetype, "video/mp4")
        r = self.c.get(f"/download/{video['id']}")
        self.assertIn("video_2026-11-23_10-03-12.mp4", r.headers["Content-Disposition"])

    def test_manual_print_can_get_a_video(self):
        with ml.connect_db(app.DB_PATH) as db:
            db.execute("INSERT INTO prints (id, name, status) VALUES (5, 'By hand', 'succeeded')")
        html = self.page("/print/5")
        self.assertIn("No timelapse of this print.", html)
        self.assertNotIn("Look on the printer now", html)
        r = self.c.post("/print/5/videos", data={"video": [
            (io.BytesIO(b"\0\0\0\x18ftypisom" + b"x" * 50), "mine.mp4"), (io.BytesIO(b"not a video at all"), "no.mp4"),
            (io.BytesIO(b"hello"), "x.txt")]}, follow_redirects=True)
        html = r.get_data(as_text=True)
        self.assertIn("Skipped (not a real video): no.mp4", html)
        self.assertIn("Only videos", html)
        self.assertIn("Video added.", html)
        self.assertEqual([(v["print_id"], v["original_name"]) for v in self.videos()], [(5, "mine.mp4")])

    def test_video_types(self):
        def kind(head):
            return uploads.video_type(mock.Mock(stream=io.BytesIO(head + b"x" * 20)))
        self.assertEqual(kind(b"\0\0\0\x14ftypqt  "), "mov")
        self.assertEqual(kind(b"\0\0\0\x14ftypmp42"), "mp4")
        self.assertEqual(kind(b"RIFF\0\0\0\0AVI "), "avi")
        self.assertEqual(kind(b"\x1a\x45\xdf\xa3"), "mkv")
        self.assertIsNone(kind(b"RIFF\0\0\0\0WEBP"))

    def test_move_a_video(self):
        self.card.add("video_2026-11-23_10-03-12.mp4")
        self.syncer.sync_printer(CFG)
        self.add_print(2, at(12, 0), at(13, 0))
        (video,) = self.videos()
        self.assertIn(f'action="/file/{video["id"]}/move"', self.page())
        r = self.c.post(f"/file/{video['id']}/move", data={"print_id": "2"})
        self.assertTrue(r.headers["Location"].endswith("/print/2#timelapse"))
        self.assertEqual([v["print_id"] for v in self.videos()], [2])
        self.assertEqual(self.rows("SELECT print_id FROM timelapses WHERE remote_name LIKE 'video_2026-11-23%'"),
                         [{"print_id": 2}])
        with ml.connect_db(app.DB_PATH) as db:   # print 1 can get its own video again
            self.assertEqual([j.id for j in tl.pending_prints(db, 1, at(14))], [1])
        for target in ("", "99", "x"):
            self.assertEqual(self.c.post(f"/file/{video['id']}/move", data={"print_id": target}).status_code, 404)

    def test_both_videos_on_the_print(self):
        self.card.add("video_2026-11-23_10-03-12.mp4")
        self.syncer.sync_printer(CFG)
        with ml.connect_db(app.DB_PATH) as db:
            own = uploads.add_row(db, 1, videos.RECORDING, "own.mp4", "Part.mp4", 5)
        html = self.page()
        self.assertLess(html.index("Made by Bambu Monitor"), html.index("From the printer"))
        self.assertIn("Has a timelapse", self.page("/?video=1"))
        self.c.post(f"/file/{own}/delete")
        self.assertEqual(len(self.videos()), 1)

    def test_own_video_does_not_hide_the_look_on_the_printer(self):
        with ml.connect_db(app.DB_PATH) as db:
            uploads.add_row(db, 1, videos.RECORDING, "own.mp4", "Part.mp4", 5)
            self.assertEqual([j.id for j in tl.pending_prints(db, 1, at(14))], [1])
        self.assertIn("Look on the printer now", self.page())

    def test_whether_the_printer_recorded(self):
        for value, text in ((0, "did not record a timelapse"), (1, "but it is not stored here")):
            with ml.connect_db(app.DB_PATH) as db:
                db.execute("UPDATE prints SET timelapse_on = ?", (value,))
            self.assertIn(text, self.page())

    def test_running_print(self):
        self.add_print(2, at(11, 40), None, status="printing")
        self.assertIn("own timelapse is fetched when the print ends", self.page("/print/2"))

    def test_settings(self):
        html = self.page("/settings")
        self.assertRegex(html, r'name="timelapse_enabled" value="1" checked')
        self.assertNotRegex(html, r'name="timelapse_delete_remote" value="1" checked')
        self.c.post("/settings", data={"timelapse_delete_remote": "1"})
        with ml.connect_db(app.DB_PATH) as db:
            cfg = tl.notify.load_settings(db)
        self.assertEqual((cfg["timelapse_enabled"], cfg["timelapse_delete_remote"]), ("0", "1"))
        html = self.page("/settings")
        self.assertNotRegex(html, r'name="timelapse_enabled" value="1" checked')
        self.assertRegex(html, r'name="timelapse_delete_remote" value="1" checked')
        self.assertIn("switched off in", self.page())

    def test_look_now_asks_the_listener(self):
        asked = []

        class Answer:
            def __init__(self, body):
                self.body = body

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                pass

            def read(self, _n):
                return self.body

        def urlopen(req, timeout=None):
            asked.append((req.full_url, req.get_method()))
            return Answer(b'{"planned": true}')
        live = mock.patch.object(app, "LIVE_URL", "http://127.0.0.1:8101/live")
        live.start()
        self.addCleanup(live.stop)
        with mock.patch.object(app.urllib.request, "urlopen", urlopen):
            r = self.c.post("/print/1/timelapse", follow_redirects=True)
        self.assertEqual(asked, [("http://127.0.0.1:8101/timelapse?printer=1&print=1", "POST")])
        self.assertIn("Looking on the printer", r.get_data(as_text=True))
        with mock.patch.object(app.urllib.request, "urlopen", side_effect=OSError("refused")):
            r = self.c.post("/print/1/timelapse", follow_redirects=True)
        self.assertIn("The listener is not running", r.get_data(as_text=True))
        self.assertEqual(self.c.post("/print/999/timelapse").status_code, 404)


if __name__ == "__main__":
    unittest.main()
