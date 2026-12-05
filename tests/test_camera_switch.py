"""Switching between the two cameras of a printer (a P3C with a BirdsEye camera)."""
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import testenv  # noqa: E402
import app  # noqa: E402
import bambu_status as bs  # noqa: E402
import mqtt_listener as ml  # noqa: E402

TWO = {"ipcam": {"current_liveview": 5, "support_liveview_cams": [5, 4], "rtsp_url": "rtsps://x"}}


class CamerasTest(unittest.TestCase):
    def test_read_from_the_report(self):
        self.assertEqual(bs.cameras(TWO), {"current": 5, "choices": [{"id": 5, "name": "BirdsEye"}, {"id": 4, "name": "Main camera"}]})
        self.assertIsNone(bs.cameras({"ipcam": {"current_liveview": 4, "support_liveview_cams": [4]}}))
        self.assertIsNone(bs.cameras({"ipcam": {"rtsp_url": "rtsps://x"}}))
        self.assertIsNone(bs.cameras({}))
        self.assertEqual(bs.cameras({"ipcam": {"support_liveview_cams": [4, 7]}})["choices"][1]["name"], "Camera 7")


class SwitchTest(unittest.TestCase):
    def setUp(self):
        testenv.reset()
        self.sup = ml.Supervisor(app.DB_PATH)
        self.t = self.sup.trackers[1] = ml.PrinterTracker(1, "P3C", app.DB_PATH)
        self.t.state = json.loads(json.dumps(TWO))
        self.t.connected = True
        self.conn = ml.PrinterConnection({"id": 1, "serial": "SERIAL", "access_code": "x", "ip": "192.0.2.1"}, self.t)
        self.conn.client = mock.MagicMock()
        self.conn.client.publish.return_value.rc = 0
        self.sup.connections[1] = (None, self.conn)

    def test_sends_the_command_of_bambu_studio(self):
        self.assertTrue(self.sup.switch_camera(1, 4))
        topic, payload = self.conn.client.publish.call_args[0]
        self.assertEqual(topic, "device/SERIAL/request")
        cmd = json.loads(payload)["camera"]
        self.assertEqual((cmd["command"], cmd["camera_id"], cmd["version"]), ("change_liveview_cam_idx", 4, 1))
        self.assertEqual(self.t.live()["cameras"]["current"], 5)

    def test_only_to_a_camera_the_printer_offers(self):
        for printer, cam in ((1, 3), (2, 4)):
            self.assertFalse(self.sup.switch_camera(printer, cam))
        self.t.state = {"ipcam": {"support_liveview_cams": [4]}}
        self.assertFalse(self.sup.switch_camera(1, 4))
        self.t.state, self.t.connected = json.loads(json.dumps(TWO)), False
        self.assertFalse(self.sup.switch_camera(1, 4))
        self.conn.client.publish.assert_not_called()

    def test_live_server(self):
        server = ml.serve_live(self.sup, "127.0.0.1", 0)
        try:
            import urllib.request
            base = f"http://127.0.0.1:{server.server_port}"
            req = urllib.request.Request(f"{base}/camera?printer=1&camera=4", data=b"", method="POST")
            with urllib.request.urlopen(req) as resp:
                self.assertEqual(json.load(resp), {"switched": True})
            req = urllib.request.Request(f"{base}/camera?printer=1&camera=x", data=b"", method="POST")
            with self.assertRaises(urllib.error.HTTPError):
                urllib.request.urlopen(req)
        finally:
            server.shutdown()


class PageTest(unittest.TestCase):
    def setUp(self):
        testenv.reset()
        self.c = app.app.test_client()
        with ml.connect_db(app.DB_PATH) as db:
            db.execute("INSERT INTO printers (id, name) VALUES (1, 'P3C')")

    def answer(self, switched):
        resp = mock.MagicMock()
        resp.__enter__.return_value.read.return_value = json.dumps({"switched": switched}).encode()
        return mock.patch.object(app.urllib.request, "urlopen", return_value=resp)

    def test_switch(self):
        with self.answer(True) as urlopen:
            r = self.c.post("/printers/1/camera/switch", data={"camera": "4"})
        self.assertEqual((r.status_code, r.get_json()), (200, {"switched": True}))
        self.assertTrue(urlopen.call_args[0][0].full_url.endswith("/camera?printer=1&camera=4"))
        with self.answer(False):
            self.assertEqual(self.c.post("/printers/1/camera/switch", data={"camera": "4"}).status_code, 409)
        self.assertEqual(self.c.post("/printers/1/camera/switch", data={"camera": "x"}).status_code, 400)
        self.assertEqual(self.c.post("/printers/9/camera/switch", data={"camera": "4"}).status_code, 404)

    def test_not_from_another_website(self):
        r = self.c.post("/printers/1/camera/switch", data={"camera": "4"}, headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(r.status_code, 403)


if __name__ == "__main__":
    unittest.main()
