"""Alerts during a print (pause, warnings, camera off) and the connection check."""
import ftplib
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import testenv  # noqa: E402
import app  # noqa: E402
import bambu_errors  # noqa: E402
import mqtt_listener as ml  # noqa: E402

SERIOUS = {"attr": 0x07008003, "code": 0x00020001}
MINOR = {"attr": 0x07008003, "code": 0x00040002}


class AlertTest(unittest.TestCase):
    def setUp(self):
        testenv.reset()
        with ml.connect_db(app.DB_PATH) as db:
            db.execute("INSERT INTO printers (id, name, ip, serial, access_code, mqtt_enabled, bambu_model) "
                       "VALUES (1, 'P2S', '192.0.2.1', 'S', 'secret12', 1, 'p2s')")
        self.sent = []
        self.t = self.tracker()

    def tracker(self):
        t = ml.PrinterTracker(1, "P2S", app.DB_PATH,
                              notifier=lambda kind, title, message, **k: self.sent.append((kind, title, message)))
        t.rtsps = True
        return t

    def send(self, t=None, **report):
        (t or self.t).handle({"print": report})

    def test_pause_once_with_the_reason(self):
        self.assertEqual(bambu_errors.describe_hms(SERIOUS)["severity"], "serious")
        self.send(gcode_state="RUNNING", task_id="1", subtask_name="Tray", layer_num=58)
        self.send(gcode_state="PAUSE", hms=[SERIOUS, MINOR])
        self.send(gcode_state="PAUSE")
        self.assertEqual([s[:2] for s in self.sent], [("paused", "Print paused: Tray")])
        self.assertIn("layer 58", self.sent[0][2])
        self.assertIn(bambu_errors.describe_hms(SERIOUS)["code"], self.sent[0][2])
        self.assertNotIn(bambu_errors.describe_hms(MINOR)["code"], self.sent[0][2])

    def test_warning_once_per_print(self):
        self.send(gcode_state="RUNNING", task_id="1", subtask_name="Tray")
        for hms in ([SERIOUS], [], [SERIOUS]):
            self.send(hms=hms)
        self.assertEqual([s[1] for s in self.sent], ["Printer warning: Tray"])
        self.send(gcode_state="FINISH")
        self.sent.clear()
        self.send(gcode_state="IDLE", hms=[SERIOUS])   # nothing is being printed
        self.assertEqual(self.sent, [])

    def test_liveview_off_once_until_it_is_back(self):
        off, on = {"rtsp_url": "disable"}, {"rtsp_url": "rtsps://x"}
        self.send(ipcam=on)
        self.send(ipcam=off)
        self.send(ipcam=off)
        self.send(self.tracker(), ipcam=off)           # the listener restarted
        self.assertEqual([s[0] for s in self.sent], ["camera"])
        self.send(ipcam=on)
        self.send(ipcam=off)
        self.assertEqual(len(self.sent), 2)

    def test_connection_check(self):
        sup = ml.Supervisor(app.DB_PATH)
        with mock.patch.object(ml, "PrinterConnection"):
            sup.sync()
        sup.trackers[1].connected = True
        self.assertIsNone(sup.check(2))
        with mock.patch.object(ml.socket, "create_connection"), mock.patch.object(ml.timelapse, "Storage") as st, \
                mock.patch.object(ml.internal, "Storage") as inside:
            inside.return_value.__enter__.return_value.timelapses.return_value = {"a.mp4": 1, "b.mp4": 2}
            st.return_value.__enter__.return_value.list.return_value = {"video_1.mp4": 1, "temp_main.video": 2}
            self.assertEqual([c["ok"] for c in sup.check(1)], [True] * 4)
            self.assertIn("1 timelapse on", sup.check(1)[2]["text"])
            self.assertIn("2 timelapses on", sup.check(1)[3]["text"])
        sup.trackers[1].state = {"ipcam": {"rtsp_url": "disable"}}
        with mock.patch.object(ml.timelapse, "Storage", side_effect=ftplib.error_perm("530 secret12 wrong")), \
                mock.patch.object(ml.internal, "Storage", side_effect=ml.internal.Error("secret12 refused")):
            checks = sup.check(1)
        self.assertEqual([c["ok"] for c in checks], [True, False, False, False])
        self.assertNotIn("secret12", json.dumps(checks))

    def test_check_button_shows_the_results(self):
        c = app.app.test_client()
        self.assertIn("/printers/1/check", c.get("/printers").get_data(as_text=True))
        resp = mock.MagicMock()
        resp.__enter__.return_value.read.return_value = b'{"checks": [{"ok": false, "text": "Camera: off."}]}'
        with mock.patch.object(app.urllib.request, "urlopen", return_value=resp):
            r = c.post("/printers/1/check")
        self.assertEqual(r.status_code, 302)
        self.assertIn("Camera: off.", c.get("/printers").get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
