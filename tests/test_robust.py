"""Things that used to leave files behind, stop the app from starting, or give an error page."""
import io
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import testenv  # noqa: E402
import app  # noqa: E402
import db  # noqa: E402
import makerworld  # noqa: E402
import mqtt_listener as ml  # noqa: E402
import thumbs  # noqa: E402
import uploads  # noqa: E402

JPEG = b"\xff\xd8\xff\xe0" + b"x" * 30


class RobustTest(unittest.TestCase):
    def setUp(self):
        testenv.reset(uploads=True)
        self.c = app.app.test_client()
        with ml.connect_db(app.DB_PATH) as con:
            con.execute("INSERT INTO prints (id, name, status) VALUES (1, 'x', 'printing')")
        add = mock.patch.object(uploads.THUMBS, "add")
        add.start()
        self.addCleanup(add.stop)

    def files(self):
        return [p.name for p in Path(app.UPLOAD_DIR).iterdir() if p.is_file()]

    def test_failed_upload_leaves_nothing(self):
        real, calls = app.uploads.new_name, []

        def second_fails(ext):
            calls.append(ext)
            if len(calls) == 2:
                raise OSError(28, "No space left on device")
            return real(ext)
        data = {"photos": [(io.BytesIO(JPEG), "a.jpg"), (io.BytesIO(JPEG), "b.jpg")]}
        with mock.patch.object(uploads, "new_name", second_fails), self.assertLogs(app.app.logger, "ERROR"), \
                mock.patch.dict(app.app.config, {"PROPAGATE_EXCEPTIONS": False}):
            self.assertEqual(self.c.post("/print/1/photos", data=data).status_code, 500)
        self.assertEqual(self.files(), [])
        with ml.connect_db(app.DB_PATH) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM files").fetchone()[0], 0)

    def test_numbers_from_the_environment(self):
        for value, want in (("", 5), ("  ", 5), ("7", 7), ("1.5", 1.5)):
            with mock.patch.dict(os.environ, {"X_NUMBER": value}):
                self.assertEqual(db.env_number("X_NUMBER", 5), want)
        with mock.patch.dict(os.environ, {"X_NUMBER": "200MB"}), self.assertLogs("bambu_monitor", "WARNING"):
            self.assertEqual(db.env_number("X_NUMBER", 5), 5)

    def test_missing_gcode_gives_a_message(self):
        with ml.connect_db(app.DB_PATH) as con:
            con.execute("INSERT INTO files (id, print_id, kind, stored_name, original_name) "
                        "VALUES (1, 1, 'model', 'gone.gcode', 'a.gcode')")
        r = self.c.post("/file/1/apply", follow_redirects=True)
        self.assertEqual(r.status_code, 200)
        self.assertIn("gcode file cannot be read", r.get_data(as_text=True))

    def test_unreadable_photo_is_tried_once(self):
        w = thumbs.Worker(app.UPLOAD_DIR)
        with mock.patch.object(thumbs, "make", return_value=False) as make:
            for _ in range(3):
                w.add("a.jpg")
                w.q.join()
        self.assertEqual(make.call_count, 1)

    def test_thumbnail_of_a_deleted_photo_is_gone(self):
        os.makedirs(os.path.join(app.UPLOAD_DIR, thumbs.SUBDIR), exist_ok=True)
        Path(thumbs.thumb_path(app.UPLOAD_DIR, "a.jpg", 600)).write_bytes(b"x")
        self.assertEqual(self.c.get("/thumb/600/a.jpg").status_code, 404)

    def test_print_that_ends_during_a_makerworld_fetch(self):
        base = app.form_base(dict(zip(app.form_to_print({}), [None] * 50)) | {"name": "x", "status": "printing"})

        def fetch(*_a):
            with ml.connect_db(app.DB_PATH) as con:
                con.execute("UPDATE prints SET status = 'succeeded', print_time_min = 12")
            raise makerworld.MakerWorldError("slow")
        with mock.patch.object(makerworld, "fetch", fetch):
            self.c.post("/print/1/edit", data={"name": "x", "status": "printing", "base": base,
                                               "source_url": "https://makerworld.com/en/models/123-x"})
        with ml.connect_db(app.DB_PATH) as con:
            self.assertEqual(tuple(con.execute("SELECT status, print_time_min FROM prints").fetchone()), ("succeeded", 12))


if __name__ == "__main__":
    unittest.main()
