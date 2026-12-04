"""The timelapses page, statistics, repeat prints, leftover files, backups and the rule for failed prints."""
import os
import re
import sqlite3
import stat
import sys
import time
import unittest
from contextlib import closing
from datetime import date
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import testenv  # noqa: E402
import app  # noqa: E402
import housekeeping  # noqa: E402
import mqtt_listener as ml  # noqa: E402
import repeats  # noqa: E402
import stats  # noqa: E402
import uploads  # noqa: E402
import videos  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        testenv.reset(uploads=True)
        self.c = app.app.test_client()
        add = mock.patch.object(uploads.THUMBS, "add")
        add.start()
        self.addCleanup(add.stop)

    def add(self, print_id, name="Boat", status="succeeded", **more):
        data = {"id": print_id, "name": name, "status": status, "plate": 1, "print_time_min": 60,
                "printed_on": f"2026-11-{print_id:02d}", "started_at": f"2026-11-{print_id:02d}T10:00:00-05:00", **more}
        with ml.connect_db(app.DB_PATH) as db:
            app.insert(db, "prints", data)

    def file(self, print_id, stored, kind=videos.TIMELAPSE, content=b"12345", name=None):
        Path(app.UPLOAD_DIR, stored).write_bytes(content)
        with ml.connect_db(app.DB_PATH) as db:
            return uploads.add_row(db, print_id, kind, stored, name or stored, len(content))

    def rows(self, sql):
        with ml.connect_db(app.DB_PATH) as db:
            return [dict(r) for r in db.execute(sql)]

    def page(self, url):
        r = self.c.get(url)
        self.assertEqual(r.status_code, 200)
        return r.get_data(as_text=True)


class VideosTest(Base):
    def test_selections_and_bulk_delete(self):
        self.assertIn("No timelapses yet", self.page("/videos"))
        self.add(1), self.add(2), self.add(3, "Cup", "failed"), self.add(4, plate=2)
        old, new = self.file(1, "a.mp4"), self.file(2, "b.mp4")
        bad, own = self.file(3, "c.mp4"), self.file(3, "d.mp4", videos.RECORDING)
        self.file(4, "e.mp4")
        photo = self.file(1, "p.jpg", "photo")
        html = self.page("/videos")
        marks = {int(i): set(m.split()) for i, m in
                 re.findall(r'name="file" value="(\d+)" data-size="5" data-is="([^"]*)"', html)}
        self.assertEqual(marks[old], {"repeated"})
        self.assertEqual(marks[new], set())            # plate 2 is another part
        self.assertEqual((marks[bad], marks[own]), ({"failed", "doubled"}, {"failed"}))
        r = self.c.post("/videos/delete", data={"file": [old, bad, photo, "x", "999"]}, follow_redirects=True)
        self.assertIn("2 videos deleted", r.get_data(as_text=True))
        self.assertEqual(sorted(n for n in os.listdir(app.UPLOAD_DIR) if "." in n), ["b.mp4", "d.mp4", "e.mp4", "p.jpg"])
        self.assertEqual(len(self.rows("SELECT id FROM prints")), 4)
        self.assertIn("No videos were selected", self.c.post("/videos/delete", follow_redirects=True).get_data(as_text=True))

    def test_recorded_but_missing(self):
        self.add(1, timelapse_on=1)
        self.assertIn("Recorded by the printer, but not stored here", self.page("/videos"))

    def test_videos_of_failed_prints(self):
        self.add(1, status="failed"), self.add(2)
        self.file(1, "a.mp4"), self.file(1, "new.mp4"), self.file(2, "b.mp4"), self.file(1, "p.jpg", "photo")
        with ml.connect_db(app.DB_PATH) as db:
            db.execute("UPDATE files SET created_at = datetime('now', '-8 days') WHERE stored_name != 'new.mp4'")
        self.assertEqual(videos.drop_failed(app.DB_PATH, app.UPLOAD_DIR), 0)     # off until chosen
        self.c.post("/settings", data={"timelapse_failed_days": "7"})
        self.assertIn('value="7" selected', self.page("/settings"))
        self.assertEqual(videos.drop_failed(app.DB_PATH, app.UPLOAD_DIR), 1)
        self.assertEqual(sorted(r["stored_name"] for r in self.rows("SELECT * FROM files")), ["b.mp4", "new.mp4", "p.jpg"])
        self.assertFalse(os.path.exists(os.path.join(app.UPLOAD_DIR, "a.mp4")))
        self.c.post("/settings", data={"timelapse_failed_days": "3; drop"})
        self.assertIn('value="0" selected', self.page("/settings"))


class RepeatsTest(Base):
    def carry(self, print_id):
        with ml.connect_db(app.DB_PATH) as db:
            repeats.carry_over(db, print_id)
        return self.rows(f"SELECT * FROM prints WHERE id = {print_id}")[0]

    def test_details_are_taken_over(self):
        self.add(1, designer="Ann", tags="toy", filament_g=12, layer_height=0.2)
        self.add(2, tags="mine")
        p = self.carry(2)
        self.assertEqual((p["designer"], p["tags"], p["filament_g"], p["layer_height"]),
                         ("Ann", "mine", 12, 0.2))

    def test_slicer_values_only_from_the_same_slice(self):
        self.add(1, designer="Ann", filament_g=12)
        for n, more in enumerate(({"plate": 2}, {"print_time_min": 90}, {"status": "failed"}), 2):
            self.add(n, **more)
            p = self.carry(n)
            self.assertEqual((p["designer"], p["filament_g"]), ("Ann", None))

    def test_material_only_when_asked(self):
        self.add(1, material="PLA", color="red")
        self.add(2)
        self.assertEqual(self.carry(2)["material"], "")
        self.c.post("/print/2/copy", data={"from": "1"})
        self.assertEqual(self.rows("SELECT material, color FROM prints WHERE id = 2"), [{"material": "PLA", "color": "red"}])

    def test_page_and_copy(self):
        self.add(1, designer="Ann"), self.add(2), self.add(3, "Cup")
        self.file(1, "m.3mf", "model", b"PK", "boat.3mf")
        self.file(1, "t.png", "photo", b"x", "thumbnail-plate-1.png")
        self.file(1, "own.jpg", "photo", b"y", "IMG_1.jpg")
        self.assertIn("Copy details and files", self.page("/print/2"))
        self.assertNotIn("Other prints of this model", self.page("/print/3"))
        r = self.c.post("/print/2/copy", data={"from": "1"}, follow_redirects=True)
        html = r.get_data(as_text=True)
        self.assertIn("Copied 1 detail and 2 files.", html)
        self.assertNotIn("Copy details and files", html)
        names = self.rows("SELECT original_name FROM files WHERE print_id = 2 ORDER BY id")
        self.assertEqual([n["original_name"] for n in names], ["boat.3mf", "thumbnail-plate-1.png"])
        self.c.post("/print/1/delete")      # the copies stand on their own
        self.assertEqual(self.c.get(f"/download/{self.rows('SELECT MIN(id) AS i FROM files')[0]['i']}").status_code, 200)
        self.assertEqual(self.c.post("/print/2/copy", data={"from": "3"}).status_code, 404)


class StatsTest(Base):
    def test_numbers(self):
        self.assertIn("Nothing to count yet", self.page("/stats"))
        self.add(1, printed_on="2026-09-30", material="PLA", filament_g=500)
        self.add(2, status="failed", fail_reason="clog"), self.add(3, status="planned"), self.add(4, status="unknown")
        with ml.connect_db(app.DB_PATH) as db:
            s = stats.load(db, date(2026, 12, 3))
        self.assertEqual((s["total"]["n"], s["total"]["rate"]), (3, 50))
        self.assertEqual([(m["month"], m["n"]) for m in s["months"]],
                         [("2026-12", 0), ("2026-11", 2), ("2026-10", 0), ("2026-09", 1)])
        self.assertEqual({m["name"] for m in s["materials"]}, {"PLA", ""})
        html = self.page("/stats")
        for text in ("Sep 2026", "Clog", "No printer", "0.50 kg"):
            self.assertIn(text, html)

    def test_year_change(self):
        self.add(1, printed_on="2025-12-30")
        with ml.connect_db(app.DB_PATH) as db:
            self.assertEqual([m["month"] for m in stats.months(db, date(2026, 1, 2))], ["2026-01", "2025-12"])


class StorageTest(Base):
    def test_leftovers(self):
        self.add(1)
        self.file(1, "a.mp4")
        thumbs_dir = Path(app.UPLOAD_DIR, "thumbs")
        thumbs_dir.mkdir()
        files = [Path(app.UPLOAD_DIR, "gone.mp4"), thumbs_dir / "gone.jpg-600.webp", thumbs_dir / "a.mp4-poster.jpg",
                 Path(app.UPLOAD_DIR, "busy.mp4.part")]
        for f in files:
            f.write_bytes(b"123")
        old = time.time() - 2 * housekeeping.FRESH_SECONDS
        for f in (*files[:3], Path(app.UPLOAD_DIR, "a.mp4")):
            os.utime(f, (old, old))
        self.assertIn("Remove 2 leftover files", self.page("/settings"))
        self.assertIn("2 leftover files removed", self.c.post("/settings/leftovers", follow_redirects=True).get_data(as_text=True))
        self.assertEqual([f.exists() for f in files], [False, False, True, True])
        self.assertTrue(Path(app.UPLOAD_DIR, "a.mp4").exists())

    def test_backup(self):
        self.add(1)
        with mock.patch.object(housekeeping, "KEEP_BACKUPS", 2), mock.patch.object(housekeeping.time, "strftime") as now:
            for n in range(3):
                now.return_value = f"bambu-monitor-2026120{n}-000000.db"
                self.assertIn("Database saved", self.c.post("/settings/backup", follow_redirects=True).get_data(as_text=True))
        names = [n for n, _size in housekeeping.backups()]
        self.assertEqual(names, ["bambu-monitor-20261202-000000.db", "bambu-monitor-20261201-000000.db"])
        path = os.path.join(housekeeping.BACKUP_DIR, names[0])
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("SELECT name FROM prints").fetchall(), [("Boat",)])


if __name__ == "__main__":
    unittest.main()
