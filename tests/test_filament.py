"""What is in the AMS slots, and the message when a spool runs low."""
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
import notify  # noqa: E402

CHIP = "A1B2C3D4E5F60718293A4B5C6D7E8F90"
NO_CHIP = {"tag_uid": "0" * 16, "tray_uuid": "0" * 32}


def tray(n=0, remain=50, chip=CHIP, **extra):
    return {"id": str(n), "tray_type": "PLA", "tray_sub_brands": "PLA Basic", "tray_info_idx": "GFA00",
            "tray_color": "1A2B3CFF", "cols": ["1A2B3CFF"], "ctype": 2, "remain": remain, "tray_uuid": chip, **extra}


def report(*trays, unit="0", **extra):
    return {"ams": {"ams": [{"id": unit, "tray": list(trays), **extra}]}}


class SlotTest(unittest.TestCase):
    def test_spool_with_chip(self):
        self.assertEqual(bs.slot(tray(2, 89)), {"slot": 3, "type": "PLA", "name": "PLA Basic", "filament": "GFA00",
                                                "colors": ["1A2B3C"], "color_name": "Dark blue", "gradient": False, "remain": 89, "grams": None})

    def test_other_brand_has_no_amount(self):
        s = bs.slot({"id": "1", "tray_type": "PETG", "tray_info_idx": "S3794182", "tray_color": "FFFFFFFF", "remain": 0, **NO_CHIP})
        self.assertEqual((s["name"], s["filament"], s["colors"], s["remain"]), (None, "S3794182", ["FFFFFF"], None))

    def test_colour_names(self):
        self.assertEqual(bs.color_name("GFA00", ["545454FF"]), "Dark Gray (10105)")
        self.assertEqual(bs.color_name("GFL99", ["FFFFFFFF"]), "White")          # another brand
        self.assertEqual([bs.color_name(None, [c]) for c in ("545454FF", "D1D3D5FF", "7CCC6CFF")], ["Dark gray", "Light gray", "Light green"])
        self.assertEqual(bs.color_name("GFL99", ["FF0000FF", "0000FFFF"]), "Red / Blue")
        self.assertIsNone(bs.color_name("GFL99", []))
        self.assertIsNone(bs.color_name("GFL99", ["nonsense"]))

    def test_empty_slot(self):
        self.assertEqual(bs.slot({"id": "3", "state": 10}), {"slot": 4, "type": None})

    def test_several_colours(self):
        cols = ["FF0000FF", "00FF00FF"]
        self.assertEqual([(s["colors"], s["gradient"]) for s in (bs.slot(tray(cols=cols, ctype=c)) for c in (0, 1))],
                         [(["FF0000", "00FF00"], True), (["FF0000", "00FF00"], False)])

    def test_ams_3p_climate_is_in_its_zone(self):
        u = ml.ams_units(report(tray(), unit="33", zone_info=[{"humidity_raw": "18", "humidity": "4", "temp": "27.5"}]))[0]
        self.assertEqual((u["name"], u["humidity_pct"], u["temp"], len(u["slots"])), ("AMS 3P", 18.0, 27.5, 1))


    def test_external_spools(self):
        def spools(*types):
            return {"vir_slot": [{"id": str(255 - i), "tray_type": t, "tray_color": "898989FF", "remain": 0, **NO_CHIP} for i, t in enumerate(types)]}
        u = ml.ams_units(spools("TPU"))
        self.assertEqual([(x["name"], x["slots"][0]["type"], x["slots"][0]["slot"], x["slots"][0]["remain"]) for x in u], [("External", "TPU", None, None)])
        self.assertFalse(ml.has_reading(u[0]))                       # nothing to record
        self.assertEqual([s["slot"] for s in bs.external_slots(spools("", "PLA"))], [2])
        self.assertEqual(len(bs.external_slots({"vt_tray": {"id": "254", "tray_type": "PETG"}})), 1)
        self.assertEqual((ml.ams_units(spools("", "")), ml.ams_units({})), ([], []))


class LowSpoolTest(unittest.TestCase):
    def setUp(self):
        testenv.reset()
        with ml.connect_db(app.DB_PATH) as db:
            db.execute("INSERT INTO printers (id, name) VALUES (1, 'P3C')")
        self.sup = ml.Supervisor(app.DB_PATH)
        self.t = self.sup.trackers[1] = ml.PrinterTracker(1, "P3C", app.DB_PATH)
        self.sent, self.works = [], True
        self.sup.notifier.deliver = self.deliver
        self.settings(notify_filament="1", ntfy_url="https://ntfy.example", ntfy_topic="t")

    def deliver(self, kind, title, message, **options):
        self.sent.append((kind, title, message))
        return self.works

    def settings(self, **values):
        with ml.connect_db(app.DB_PATH) as db:
            notify.save_settings(db, values)

    def check(self, *trays):
        self.sent.clear()
        self.t.state = report(*trays)
        self.sup.check_spools()
        return [s[2] for s in self.sent]

    def test_once_per_spool_and_again_after_a_refill(self):
        self.assertEqual(self.check(tray(0, 11)), [])
        self.assertEqual(self.check(tray(0, 10), tray(1, 60, "B" * 32)), ["AMS A slot 1: PLA Basic Dark blue, 10% left"])
        self.assertEqual(self.sent[0][:2], ("filament", "Filament low: P3C"))
        self.assertEqual(self.check(tray(0, 9)), [])
        self.assertEqual(self.check(tray(2, 8)), [])              # moved to another slot: the same spool
        self.assertEqual(self.check(tray(0, 100)), [])
        self.assertEqual(len(self.check(tray(0, 5))), 1)

    def test_one_message_for_several_spools(self):
        self.assertEqual(self.check(tray(0, 3), tray(1, 4, "B" * 32)),
                         ["AMS A slot 1: PLA Basic Dark blue, 3% left\nAMS A slot 2: PLA Basic Dark blue, 4% left"])

    def test_limit_from_the_settings(self):
        self.settings(low_percent="25")
        self.assertEqual(len(self.check(tray(0, 25))), 1)

    def test_tried_again_when_sending_failed(self):
        self.works = False
        self.assertEqual(len(self.check(tray(0, 3))), 1)
        self.works = True
        self.assertEqual(len(self.check(tray(0, 3))), 1)
        self.assertEqual(self.check(tray(0, 3)), [])

    def test_off_by_default_and_silent_without_a_chip(self):
        self.assertEqual(self.check(tray(0, 0, "0" * 32)), [])
        self.settings(notify_filament="0")
        self.assertEqual(self.check(tray(0, 3)), [])
        self.assertFalse(notify.enabled({"ntfy_url": "https://ntfy.example", "ntfy_topic": "t"}, "filament"))


class PageTest(unittest.TestCase):
    def setUp(self):
        testenv.reset()
        self.c = app.app.test_client()

    def test_setting(self):
        self.assertIn('name="low_percent" min="1" max="99" value="10"', self.c.get("/settings").get_data(as_text=True))
        for sent, kept in (("25", "25"), ("400", "99"), ("x", "10")):
            self.c.post("/settings", data={"low_percent": sent, "notify_filament": "1"})
            self.assertIn(f'max="99" value="{kept}"', self.c.get("/settings").get_data(as_text=True))

    def test_live_adds_names_and_low(self):
        with ml.connect_db(app.DB_PATH) as db:
            db.execute("INSERT INTO prints (id, name) VALUES (1, 'x')")
            db.execute("INSERT INTO files (print_id, kind, stored_name, original_name) VALUES (1, 'model', 'a.3mf', 'a.3mf')")
        slots = [bs.slot(tray(0, 3)), bs.slot({"id": "1", "tray_type": "PETG", "tray_info_idx": "S37", **NO_CHIP}), bs.slot({"id": "2"})]
        resp = mock.MagicMock()
        resp.__enter__.return_value.read.return_value = json.dumps({"printers": [{"printer_id": 1, "ams": [{"id": "0", "slots": slots}]}]}).encode()
        with mock.patch.object(app.urllib.request, "urlopen", return_value=resp), \
                mock.patch.object(app.slicer, "filament_names", return_value={"S37": "SUNLU PETG"}):
            got = self.c.get("/api/live").get_json()["printers"][0]["ams"][0]["slots"]
        self.assertEqual([(s["name"], s["low"]) for s in got], [("PLA Basic", True), ("SUNLU PETG", False), (None, False)])

    def test_past_prints_name_their_colours(self):
        with ml.connect_db(app.DB_PATH) as db:
            db.execute("INSERT INTO prints (id, name, status) VALUES (1, 'x', 'succeeded')")
            t = ml.PrinterTracker(1, "p", app.DB_PATH)
            t.state = report(tray(0, tray_color="545454FF", cols=["545454FF"]),
                             {"id": "1", "tray_type": "PETG", "tray_info_idx": "S37", "tray_color": "FFFFFFFF", **NO_CHIP})
            t._save_ams(db, 1)
            # a print from before the names were saved: only type and colour
            db.execute("INSERT INTO print_ams (print_id, ams_id, tray_id, tray_type, tray_color) VALUES (1, '0', '2', 'PLA', 'D02020FF')")
            saved = [tuple(r) for r in db.execute("SELECT tray_id, filament, name, color_name FROM print_ams ORDER BY tray_id")]
        self.assertEqual(saved, [("0", "GFA00", "PLA Basic", "Dark Gray (10105)"), ("1", "S37", None, "White"),
                                 ("2", None, None, None)])
        page = self.c.get("/print/1").get_data(as_text=True)
        self.assertIn('title="PLA Basic · Dark Gray (10105) · #545454"', page)
        self.assertIn("<small>Dark Gray (10105)</small>", page)
        self.assertIn('title="PLA · Red · #d02020"', page)          # nearest plain colour
        cards = self.c.get("/").get_data(as_text=True)
        self.assertIn('title="Dark Gray (10105), White, Red"', cards)
        self.assertIn('<i class="sw" style="background:#545454" title="Dark Gray (10105)"></i>', cards)

    def test_past_prints_keep_the_external_spool(self):
        def spools(*types):
            return {"vir_slot": [{"id": str(255 - i), "tray_type": t, "tray_color": "7CCC6CFF", **NO_CHIP} for i, t in enumerate(types)]}
        one = {**report(tray(0)), **spools("TPU")}
        self.assertEqual([s[:4] for s in ml.ams_slots(one)], [("0", "0", "PLA", "1A2B3CFF"), ("external", "", "TPU", "7CCC6CFF")])
        self.assertEqual([s[:3] for s in ml.ams_slots(spools("", "PETG"))], [("external", "2", "PETG")])
        self.assertEqual(ml.ams_slots({"vt_tray": {"id": "254", "tray_type": "PLA"}})[0][:3], ("external", "", "PLA"))
        with ml.connect_db(app.DB_PATH) as db:
            db.execute("INSERT INTO prints (id, name, status) VALUES (1, 'x', 'succeeded')")
            t = ml.PrinterTracker(1, "p", app.DB_PATH)
            t.state = one
            t._save_ams(db, 1)
        page = self.c.get("/print/1").get_data(as_text=True)
        self.assertIn('<small class="num">External spool</small><small>Light green</small>', page)
        self.assertIn('<small class="num">AMS A · slot 1</small>', page)
        self.assertIn("Light green", self.c.get("/").get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
