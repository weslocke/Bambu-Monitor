"""MQTT listener for Bambu Lab printers (it only listens, apart from the camera switch).

Connects per printer (with the IP, serial number and access code from the printer settings)
to mqtts://<ip>:8883, subscribes to device/<serial>/report. It publishes only the camera switch (PrinterConnection.switch_camera).
Follows print.gcode_state and keeps the prints in the database up to date. The live status is
kept in memory and served as JSON at http://<LIVE_HOST>:<LIVE_PORT>/live.

When a print ends, its timelapse is fetched from the printer's storage (timelapse.py, internal.py).

Run:  python mqtt_listener.py
"""
import copy
import ftplib
import json
import logging
import os
import re
import socket
import sqlite3
import ssl
import threading
import time
import urllib.parse
from concurrent.futures import Future
from contextlib import contextmanager
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import bambu_errors
import bambu_models
import bambu_status
import camera
import internal
import maintenance
import notify
import recorder
import repeats
import thumbs
import timelapse
import uploads
import videos
from bambu_errors import CANCELLED, error_code
from db import DB_PATH, FRAMES_DIR, UPLOAD_DIR, connect, init_db
from maintenance import now_local

LIVE_HOST = os.environ.get("LIVE_HOST", "127.0.0.1")
LIVE_PORT = int(os.environ.get("LIVE_PORT", "8101"))
RELOAD_SECONDS = int(os.environ.get("MQTT_RELOAD_SECONDS", "60"))

AMS_INTERVAL = timedelta(minutes=10)   # at most one stored AMS reading per unit per 10 minutes
OUTAGE = timedelta(minutes=1)          # no messages for this long: the printer may have moved on to another job
SAMPLE_INTERVAL = timedelta(minutes=1) # time series per print: at most one point per minute (plus one at every stage change)
ACTIVE = {"PREPARE", "RUNNING", "PAUSE"}
DONE = {"FINISH": "succeeded", "FAILED": "failed"}

NO_END = "End not observed (listener was not connected). Check the status yourself."

log = logging.getLogger("bambu_monitor.mqtt")


def _by_id(items):
    """{id: item} when every item is a dict with its own id, else None."""
    if not isinstance(items, list) or not all(isinstance(i, dict) and i.get("id") is not None for i in items):
        return None
    out = {str(i["id"]): i for i in items}
    return out if len(out) == len(items) else None


def deep_merge(dst, src, full=False):
    """Merges a (possibly partial) status message into the known status. Lists whose items have an id (AMS
    units, trays, nozzles) are merged per item, unless the message is complete; other lists are replaced."""
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            deep_merge(dst[k], v, full)
            continue
        old, new = (None, None) if full else (_by_id(dst.get(k)), _by_id(v))
        if not old or not new:
            dst[k] = v
            continue
        for i, item in new.items():
            if i in old and set(item) - {"id", "state"}:
                deep_merge(old[i], item)
            else:   # a new item, or an emptied slot: only its id (and state) are sent
                old[i] = item
        dst[k] = list(old.values())
    return dst


def drop_missing_ams(state):
    """Removes AMS units that ams_exist_bits (bit n = unit n) says are gone: a partial message does not."""
    ams = state.get("ams")
    if not isinstance(ams, dict) or not isinstance(ams.get("ams"), list):
        return
    try:
        bits = int(str(ams["ams_exist_bits"]), 16)
        ams["ams"] = [u for u in ams["ams"] if int(u["id"]) >= 4 or bits >> int(u["id"]) & 1]
    except (KeyError, TypeError, ValueError):
        pass   # bits not sent, or ids we do not know: leave the list alone


def ams_slots(state):
    """Rows for print_ams: every AMS slot with filament, then the external spools (ams_id 'external', tray_id
    their number from 1, or '' when the printer has only one)."""
    found = [(str(unit.get("id", "")), str(tray.get("id", "")), tray)
             for unit in bambu_status.ams_list(state) for tray in bambu_status.trays(unit) if tray.get("tray_type")]
    found += [("external", str(n or ""), tray) for n, tray in bambu_status.external_trays(state)]
    slots = []
    for ams_id, tray_id, tray in found:
        color = str(tray.get("tray_color") or "")
        about = bambu_status.slot(tray)
        slots.append((ams_id, tray_id, str(tray["tray_type"])[:40],
                      color.upper() if re.fullmatch(r"[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?", color) else "",
                      *(str(about[k])[:80] if about.get(k) else None for k in ("filament", "name", "color_name"))))
    return slots


def _num(value, cast=float):
    """'24.6' → 24.6; empty, invalid or exactly 0 (sensor missing or no reading yet) → None."""
    try:
        v = cast(float(value))
    except (TypeError, ValueError):
        return None
    return v or None


def ams_units(state):
    """Humidity, temperature and slots per AMS unit. Only newer firmware sends humidity_pct (humidity_raw);
    humidity_level is Bambu's level 1–5."""
    units = []
    for unit in bambu_status.ams_list(state):
        if unit.get("id") is None:
            continue
        zones = unit.get("zone_info")   # the AMS 3H and 3P give their climate per zone
        air = zones[0] if isinstance(zones, list) and zones and isinstance(zones[0], dict) else unit
        u = {"id": str(unit["id"]), "name": bambu_status.ams_name(unit["id"]), "humidity_pct": _num(air.get("humidity_raw")),
             "humidity_level": _num(air.get("humidity"), int), "temp": _num(air.get("temp")),
             "slots": [bambu_status.slot(t) for t in bambu_status.trays(unit)]}
        if u["slots"] or has_reading(u):
            units.append(u)
    external = bambu_status.external_slots(state)
    if external:
        units.append({"id": "external", "name": "External", "humidity_pct": None, "humidity_level": None, "temp": None, "slots": external})
    return units


def has_reading(unit):
    return any(unit[k] is not None for k in ("humidity_pct", "humidity_level", "temp"))


@contextmanager
def connect_db(db_path):
    """Connection that commits on success and is always closed."""
    db = connect(db_path)
    try:
        yield db
        db.commit()
    finally:
        db.close()


class PrinterTracker:
    """Follows the status of one printer. Independent of MQTT so that it can be tested."""

    def __init__(self, printer_id, printer_name, db_path, clock=now_local, notifier=None):
        self.printer_id = printer_id
        self.notifier = notifier  # callable(kind, title, message, tags, priority, path, picture) or None
        self.snapshotter = None   # callable(print_id, status): camera image at the end, or None. Returns a function
                                  # that waits for the image, for in the notification
        self.photographer = None  # callable(): what the camera shows now (a JPEG or None), or None
        self.modeler = None       # callable(): a print runs, its sliced file can be fetched; or None
        self.model_stage = None   # (print_id, whether it has a layer yet) at the last call of it
        self.timelapser = None    # callable(print_id): a print ended, its timelapse can be fetched; or None
        self.printer_name = printer_name
        self.db_path = db_path
        self.clock = clock
        self.state = {}
        self.gcode_state = None   # last seen gcode_state (None = nothing received yet)
        self.print_id = None      # the 'printing' record we are following
        self.task_id = None
        self.deleted = False      # the print we followed was deleted: do not follow the rest of it
        self.last_task = None     # task_id while the printer was not printing (so of the previous job)
        self.provisional = None   # name given at the start, while the job data may still arrive in parts
        self.liveview_off = None  # what the printer last said about LAN Only Liveview
        self.recorded = None      # print_id for which the printer records a timelapse
        self.rtsps = False        # the camera works through LAN Only Liveview (set by the Supervisor)
        self.warned = (None, frozenset())   # (print_id, HMS codes already reported for it)
        self.interrupted = None   # (print_id, task_id) closed because the printer went idle halfway
        self.last_print = None    # the print that ended last: the timelapse file the printer names next is its
        self.connected = False
        self.last_message = None
        self.ams_saved = {}       # ams_id -> time of the last stored reading
        self.settings_saved = (None, frozenset())   # (print_id, fields already written to the print record)
        self.last_sample = (None, None, None)       # (print_id, time, stage) of the last data point
        self.lock = threading.Lock()

    # ---------- messages ----------

    def handle(self, payload):
        report = payload.get("print")
        if not isinstance(report, dict):
            return
        with self.lock:
            now, before = self.clock(), self._progress()
            outage = self.last_message is not None and now - self.last_message > OUTAGE
            old_video = bambu_status.timelapse_file(self.state) if self.state else None
            # msg 0 = complete report, 1 = only what changed; some models send few complete ones
            deep_merge(self.state, copy.deepcopy(report), full=report.get("msg") == 0)
            drop_missing_ams(self.state)
            self.last_message = now
            new = self.state.get("gcode_state")
            task = str(self.state.get("task_id") or "") or None
            following = self.print_id is not None or self.deleted
            if new in ACTIVE and self.gcode_state in ACTIVE and (
                    not following or self._other_job(task, before, outage)):
                # New job without having seen the previous one end (e.g. during a connection outage), or
                # recording the start failed a moment ago.
                self._end_unseen()
                self._start(task, first_seen=False, report=report)
                self.gcode_state = new
            elif new != self.gcode_state:
                prev = self.gcode_state
                log.info("printer %s: %s -> %s", self.printer_id, prev, new)
                self._transition(prev, new, task, report)
                if new == "PAUSE" and prev in ACTIVE:
                    self._alert_pause()
                self.gcode_state = new   # only now: after an error the next message tries again
            elif self.provisional is not None and self.print_id:
                self._complete_job(report)
            if new not in ACTIVE:
                self.last_task, self.deleted, self.provisional = task, False, None
            elif self.print_id:
                self._save_settings(self.print_id, report)
                if new == "RUNNING" and bambu_status.timelapse_on(self.state) and self.recorded != self.print_id:
                    with connect_db(self.db_path) as db:
                        db.execute("UPDATE prints SET timelapse_on = 1 WHERE id = ?", (self.print_id,))
                    self.recorded = self.print_id
                self._record_sample(self.print_id)
                if new == "RUNNING":
                    self._look_for_model()
            self._note_timelapse(old_video)
            self._warn()
            self._record_ams()   # last: an error here must not hold up the tracking

    def _progress(self):
        """What identifies the job besides its task_id, which is 0 for every LAN print."""
        return (self.state.get("subtask_name") or None, bambu_status.as_int(self.state.get("mc_percent")))

    def _other_job(self, task, before, outage):
        """Whether a report during a print is about another job than the one we follow."""
        if task and self.task_id and task != self.task_id:
            return True
        if not outage or (task or "0") != "0":
            return False
        (old_name, old_percent), (name, percent) = before, self._progress()
        return bool(old_name and name and old_name != name) or (
            old_percent is not None and percent is not None and percent <= old_percent - 5)

    def _look_for_model(self):
        """The sliced file is on the printer by now. Once more at the first layer, in case it was not."""
        stage = (self.print_id, bool(bambu_status.as_int(self.state.get("layer_num"))))
        if self.modeler is not None and stage != self.model_stage:
            self.model_stage = stage
            self.modeler()

    def _note_timelapse(self, old):
        """The printer names the video of a print once it is written: that settles which file is whose.
        The first report after a start may name an older one, so only a change counts."""
        new = bambu_status.timelapse_file(self.state)
        if not new or old is None or new == old:
            return
        target = self.print_id or self.last_print
        if target is None:
            return
        with connect_db(self.db_path) as db:
            db.execute("UPDATE prints SET timelapse_file = ? WHERE id = ?", (new, target))
        log.info("printer %s: the timelapse of print %s is %s", self.printer_id, target, new)

    def _end_unseen(self):
        if self.print_id is not None:
            self._close_stale(self.print_id)
        self.print_id = self.task_id = None
        self.deleted = False

    def _transition(self, prev, new, task, report):
        if new in ACTIVE:
            if self.print_id is not None and prev is not None and prev not in ACTIVE \
                    and not (self.task_id and self.task_id != "0" and task == self.task_id):
                self._end_unseen()   # task_id is 0 for every LAN print, so it does not identify the job
            if self.print_id is None and not self.deleted and not self._reopen(task):
                self._start(task, first_seen=prev is None, report=report)
        elif new in DONE:
            target = self.print_id
            if target is None and prev is None:
                # Listener starts while the print has already ended: close this job's open record.
                target = self._find_running(task)
            if target is not None:
                if target == self.print_id:
                    self._record_sample(target, force=True)   # last point: the end
                self._finish(target, DONE[new], seen_live=prev is not None)
            self.print_id = None
            self.task_id = None
        elif new is not None and (self.print_id is not None or prev is None):
            # Idle without an end: the printer lost power or was restarted halfway.
            if self.print_id is not None:
                stopped = (self.print_id, self.task_id)
                self._end_unseen()
                self.interrupted = stopped
            else:
                self._close_open()

    # ---------- database ----------

    def _reopen(self, task):
        """Carries on with a print that was interrupted (the printer resumes it after a power loss)."""
        stopped, self.interrupted = self.interrupted, None
        if stopped is None or not task or task == "0" or task != stopped[1]:
            return False
        with connect_db(self.db_path) as db:
            done = db.execute("UPDATE prints SET status = 'printing', notes = TRIM(REPLACE(notes, ?, ''), char(10)) "
                              "WHERE id = ? AND status = 'unknown'", (NO_END, stopped[0])).rowcount
        if done:
            self.print_id, self.task_id = stopped
            log.info("printer %s: print %s goes on after an interruption", self.printer_id, stopped[0])
        return bool(done)

    def _open_records(self):
        """This printer's 'printing' records made by the listener; one entered by hand is not ours."""
        with connect_db(self.db_path) as db:
            return db.execute("SELECT id, task_id FROM prints WHERE printer_id = ? AND status = 'printing' "
                              "AND source = 'mqtt' ORDER BY id DESC", (self.printer_id,)).fetchall()

    def _close_open(self):
        for r in self._open_records():
            self._close_stale(r["id"])

    def _find_running(self, task):
        """Finds this printer's 'printing' record. A record of another job is closed."""
        rows = self._open_records()
        match = None
        for r in rows:
            if match is None and (not task or not r["task_id"] or r["task_id"] == task):
                match = r["id"]
            else:
                self._close_stale(r["id"])
        return match

    def _start(self, task, first_seen, report):
        if not first_seen and "task_id" not in report and task == self.last_task:
            task = None   # still the previous job's; the new one follows in a later, partial report
        if first_seen:
            existing = self._find_running(task)
        else:   # the start was seen, so this is a new job: whatever is still open never got its end
            existing = None
            self._close_open()
        now = self.clock()
        name = (self.state.get("subtask_name") or "").strip()[:200] or "Untitled print"
        with connect_db(self.db_path) as db:
            if existing is not None:
                print_id = existing
                db.execute("UPDATE prints SET task_id = COALESCE(task_id, ?) WHERE id = ?", (task, existing))
                log.info("printer %s: resuming print %s", self.printer_id, existing)
            else:
                notes = ("Start not seen live: the listener started during the print, start time and duration are approximate."
                         if first_seen and self.state.get("gcode_state") != "PREPARE" else "")
                cur = db.execute(
                    "INSERT INTO prints (name, status, printer_id, printed_on, started_at, task_id, source, notes) "
                    "VALUES (?, 'printing', ?, ?, ?, ?, 'mqtt', ?)",
                    (name, self.printer_id, now.date().isoformat(), now.isoformat(), task, notes))
                print_id = cur.lastrowid
                log.info("printer %s: new print %s (%s)", self.printer_id, print_id, name)
            self._save_ams(db, print_id)
        self.print_id, self.task_id = print_id, task   # after the commit
        self.provisional = None if existing is not None or {"task_id", "subtask_name"} <= set(report) else name

    def _complete_job(self, report):
        """Fills in the name and task_id when a partial report brings them after the start. A name that
        the user changed in the meantime stays."""
        name = str(report.get("subtask_name") or "").strip()[:200]
        task = str(report.get("task_id") or "") or None
        with connect_db(self.db_path) as db:
            if name:
                db.execute("UPDATE prints SET name = ? WHERE id = ? AND name = ?", (name, self.print_id, self.provisional))
            if task and self.task_id is None:
                db.execute("UPDATE prints SET task_id = ? WHERE id = ?", (task, self.print_id))
        if task and self.task_id is None:
            self.task_id = task
        if name:
            self.provisional = name if self.task_id is None else None

    def _forget(self, print_id):
        log.info("printer %s: print %s was deleted while printing; the rest of it is not recorded",
                 self.printer_id, print_id)
        self.print_id, self.deleted = None, True

    def _finish(self, print_id, status, seen_live=True):
        now = self.clock()
        err = self.state.get("print_error") if status == "failed" else None
        with connect_db(self.db_path) as db:
            row = db.execute("SELECT name, started_at, notes FROM prints WHERE id = ?", (print_id,)).fetchone()
            if row is None:
                return
            minutes = None
            if row["started_at"]:
                try:
                    start = datetime.fromisoformat(row["started_at"])
                    minutes = max(0, round((now - start).total_seconds() / 60))
                except ValueError:
                    pass
            notes = row["notes"] or ""
            if not seen_live:
                extra = "End not seen live: the end time is when the listener started."
                notes = f"{notes}\n{extra}".strip()
            fail_note = fail_reason = None
            if status == "failed":
                fail_note, fail_reason = self._fail_info(err)
            db.execute(
                "UPDATE prints SET status = ?, finished_at = ?, print_time_min = ?, print_error = ?, "
                "fail_note = COALESCE(NULLIF(fail_note, ''), ?), fail_reason = COALESCE(NULLIF(fail_reason, ''), ?), "
                "notes = ? WHERE id = ?",
                (status, now.isoformat(), minutes, int(err) if err else None, fail_note, fail_reason, notes, print_id))
            if bambu_status.timelapse_on(self.state) is not None:
                db.execute("UPDATE prints SET timelapse_on = 0 WHERE id = ? AND timelapse_on IS NULL", (print_id,))
            self._save_ams(db, print_id)
            carried = repeats.carry_over(db, print_id)
        if carried:
            log.info("printer %s: print %s: taken over from an earlier print of it: %s",
                     self.printer_id, print_id, ", ".join(carried))
        self.last_print = print_id
        log.info("printer %s: print %s %s", self.printer_id, print_id, status)
        if self.timelapser is not None:
            try:
                self.timelapser(print_id)
            except Exception:
                log.exception("printer %s: planning the timelapse download failed", self.printer_id)
        if seen_live:   # no notification or photo for an end only noticed after a restart
            self._notify(print_id, row["name"], status, minutes, fail_note, self._snapshot(print_id, status))

    def _snapshot(self, print_id, status):
        if self.snapshotter is None:
            return None
        try:
            return self.snapshotter(print_id, status)
        except Exception:
            log.exception("printer %s: starting the camera snapshot failed", self.printer_id)
            return None

    def _notify(self, print_id, name, status, minutes, fail_note, picture):
        options = {"path": f"/print/{print_id}", "picture": picture}
        if status == "succeeded":
            took = f" · {minutes // 60}h {minutes % 60:02d}m" if minutes is not None else ""
            self._send("finish", f"Print finished: {name}", f"{self.printer_name}{took}",
                       tags=["white_check_mark"], **options)
        else:
            self._send("failed", f"Print failed: {name}",
                       f"{self.printer_name}\n{fail_note or 'No error code from the printer.'}",
                       tags=["x"], priority=4, **options)

    def _send(self, kind, title, message, **options):
        if self.notifier is None:
            return
        try:
            self.notifier(kind, title, message, **options)
        except Exception:
            log.exception("printer %s: sending the notification failed", self.printer_id)

    def _serious(self):
        """Active printer warnings worth a message: {code: text}."""
        return {h["code"]: bambu_errors.label(h) for h in bambu_errors.describe_hms_list(self.state.get("hms"))
                if h["severity"] in ("fatal", "serious")}

    def _job_name(self):
        return (self.state.get("subtask_name") or "").strip()[:200] or "Untitled print"

    def _alert_pause(self):
        hms = self._serious()
        self.warned = (self.print_id, frozenset(hms))   # in this message, so not once more on its own
        _code, why = bambu_status.phase(self.state)
        layer = bambu_status.as_int(self.state.get("layer_num"))
        lines = [self.printer_name + (f" · layer {layer}" if layer else ""), *([why] if why and why != "Paused" else []),
                 *hms.values()]
        self._send("paused", f"Print paused: {self._job_name()}", "\n".join(lines), tags=["pause_button"], priority=4,
                   path=f"/print/{self.print_id}" if self.print_id else "/", picture=self.photographer)

    def _warn(self):
        """Reports new serious warnings during a print, and a camera that was switched off."""
        if self.print_id is not None and self.gcode_state in ACTIVE:
            hms = self._serious()
            known = self.warned[1] if self.warned[0] == self.print_id else frozenset()
            new = [text for code, text in hms.items() if code not in known]
            self.warned = (self.print_id, known | frozenset(hms))
            if new:
                self._send("paused", f"Printer warning: {self._job_name()}", "\n".join([self.printer_name, *new]),
                           tags=["warning"], priority=4, path=f"/print/{self.print_id}", picture=self.photographer)
        off = bambu_status.liveview_off(self.state) if self.rtsps else None
        if off is None or off == self.liveview_off:
            return
        key = f"liveview_off_{self.printer_id}"   # remembered, so a restart of the listener does not repeat it
        with connect_db(self.db_path) as db:
            known = notify.load_settings(db).get(key) == "1"
            notify.save_settings(db, {key: "1" if off else "0"})
        self.liveview_off = off
        if off and not known:
            self._send("camera", f"Camera off: {self.printer_name}",
                       "LAN Only Liveview is off, so there is no live video, end photo or Bambu Monitor timelapse. "
                       "The printer probably restarted. Switch it back on at the printer's screen.", tags=["camera"], path="/printers")

    def _fail_info(self, err):
        """(explanation, suggested fail reason) for a failed print, from print_error and active HMS."""
        hms = bambu_errors.describe_hms_list(self.state.get("hms"))
        lines = []
        d = bambu_errors.describe_print_error(err)
        if d and int(err) == CANCELLED:
            lines.append("Cancelled on the printer.")
        elif d:
            lines.append(f"Printer error {d['code']}: {d['text']}" if d["text"] else f"Printer error {d['code']}")
        lines += [f"HMS {bambu_errors.label(h)}" for h in hms]
        return ("\n".join(lines) or None), bambu_errors.suggest_fail_reason(err, hms)

    # Fields written to the print record at the start, but only while they are still empty.
    # If they only arrive later (e.g. the full report after a restart), they are filled in then.
    SETTINGS_COLUMNS = ("nozzle", "nozzle_type", "plate_type", "plate", "plate_count", "speed_profile",
                        "spaghetti_detection", "first_layer_inspection")
    JOB_COLUMNS = {"plate", "plate_count", "speed_profile"}

    def _save_settings(self, print_id, report):
        info = {k: v for k, v in bambu_status.print_settings(self.state).items() if k in self.SETTINGS_COLUMNS}
        if self.state.get("gcode_state") == "PREPARE" and "plate_idx" not in report:   # still the previous job's
            info = {k: v for k, v in info.items() if k not in self.JOB_COLUMNS}
        done = self.settings_saved[1] if self.settings_saved[0] == print_id else frozenset()
        new = {k: v for k, v in info.items() if k not in done}
        if not new:
            return
        with connect_db(self.db_path) as db:
            db.execute(f"UPDATE prints SET {', '.join(f'{k} = COALESCE(NULLIF({k}, ?), ?)' for k in new)} WHERE id = ?",
                       [x for v in new.values() for x in ("", v)] + [print_id])
        self.settings_saved = (print_id, done | frozenset(new))

    def _record_sample(self, print_id, force=False):
        now = self.clock()
        point = bambu_status.sample(self.state)
        last_id, last_at, last_stage = self.last_sample
        if last_id != print_id:   # (re)start: this print's last point from the database
            with connect_db(self.db_path) as db:
                row = db.execute("SELECT recorded_at, stage FROM print_samples WHERE print_id = ? "
                                 "ORDER BY recorded_at DESC LIMIT 1", (print_id,)).fetchone()
            last_at, last_stage = (datetime.fromisoformat(row[0]), row[1]) if row else (None, None)
        if not force and last_at is not None and now - last_at < SAMPLE_INTERVAL and point["stage"] == last_stage:
            self.last_sample = (print_id, last_at, last_stage)
            return
        if all(point[k] is None for k in ("nozzle", "bed", "chamber", "stage")):
            return
        try:
            with connect_db(self.db_path) as db:
                db.execute(f"INSERT INTO print_samples (print_id, recorded_at, {', '.join(point)}) "
                           f"VALUES (?, ?, {', '.join('?' * len(point))})", (print_id, now.isoformat(), *point.values()))
        except sqlite3.IntegrityError:   # foreign key: the print no longer exists
            self._forget(print_id)
            return
        self.last_sample = (print_id, now, point["stage"])

    def _close_stale(self, print_id):
        with connect_db(self.db_path) as db:
            db.execute("UPDATE prints SET status = 'unknown', "
                       "notes = TRIM(COALESCE(notes, '') || char(10) || ?) WHERE id = ? AND status = 'printing'",
                       (NO_END, print_id))
        log.warning("printer %s: print %s had no end, marked as 'unknown'", self.printer_id, print_id)

    def _record_ams(self):
        units = [u for u in ams_units(self.state) if has_reading(u)]
        now = self.clock()
        unknown = [u["id"] for u in units if u["id"] not in self.ams_saved]
        if unknown:   # first message after a (re)start: last reading per unit from the database
            with connect_db(self.db_path) as db:
                for ams_id in unknown:
                    row = db.execute("SELECT MAX(recorded_at) FROM ams_readings WHERE printer_id = ? AND ams_id = ?",
                                     (self.printer_id, ams_id)).fetchone()
                    self.ams_saved[ams_id] = datetime.fromisoformat(row[0]) if row[0] else None
        due = [u for u in units if self.ams_saved[u["id"]] is None or now - self.ams_saved[u["id"]] >= AMS_INTERVAL]
        if not due:
            return
        with connect_db(self.db_path) as db:
            db.executemany("INSERT INTO ams_readings (printer_id, ams_id, humidity_pct, humidity_level, temp, recorded_at) "
                           "VALUES (?, ?, ?, ?, ?, ?)",
                           [(self.printer_id, u["id"], u["humidity_pct"], u["humidity_level"], u["temp"], now.isoformat())
                            for u in due])
        for u in due:
            self.ams_saved[u["id"]] = now

    def _save_ams(self, db, print_id):
        slots = ams_slots(self.state)
        if not slots:
            return
        db.execute("DELETE FROM print_ams WHERE print_id = ?", (print_id,))
        db.executemany("INSERT INTO print_ams (print_id, ams_id, tray_id, tray_type, tray_color, filament, name, color_name) "
                       "VALUES (?,?,?,?,?,?,?,?)",
                       [(print_id, *s) for s in slots])

    def spools(self):
        """{chip number: (text, % left)} of the spools in the AMS whose remaining amount is known."""
        out = {}
        with self.lock:
            for unit in bambu_status.ams_list(self.state):
                for tray in bambu_status.trays(unit):
                    s, number = bambu_status.slot(tray), bambu_status.spool_id(tray)
                    if number and s.get("remain") is not None:
                        out[number] = (f"{bambu_status.ams_name(unit.get('id'))} slot {s['slot']}: "
                                       f"{' '.join(filter(None, (s['name'] or s['type'], s['color_name'])))}, {s['remain']}% left", s["remain"])
        return out

    # ---------- live status ----------

    def progress(self):
        """For the recorder: what is being printed and how far it is."""
        with self.lock:
            return recorder.progress(self.state, self.print_id)

    def live(self):
        with self.lock:
            s = self.state

            def as_int(v):
                try:
                    return int(v)
                except (TypeError, ValueError):
                    return None
            phase_code, phase_text = bambu_status.phase(s)
            return {
                "printer_id": self.printer_id,
                "printer": self.printer_name,
                "connected": self.connected,
                "gcode_state": self.gcode_state,
                "name": s.get("subtask_name") or None,
                "percent": as_int(s.get("mc_percent")),
                "remaining_min": as_int(s.get("mc_remaining_time")),
                "layer": as_int(s.get("layer_num")),
                "total_layers": as_int(s.get("total_layer_num")),
                "print_id": self.print_id,
                "error": error_code(s.get("print_error")),
                "error_text": (bambu_errors.describe_print_error(s.get("print_error")) or {}).get("text"),
                "hms": bambu_errors.describe_hms_list(s.get("hms")),
                "ams": ams_units(s),
                "updated_at": self.last_message.isoformat() if self.last_message else None,
                "phase_code": phase_code,
                "phase": phase_text,
                "temps": {k: {"cur": v[0], "target": v[1]} for k, v in bambu_status.temperatures(s).items()},
                "nozzles": bambu_status.nozzles(s),   # dual-nozzle printers only
                "fans": bambu_status.fans(s),
                "speed": bambu_status.speed(s),
                "tray": bambu_status.active_tray(s),
                "plate_idx": as_int(s.get("plate_idx")),
                "plate_cnt": as_int(s.get("plate_cnt")),
                "liveview_off": bambu_status.liveview_off(s),
                "cameras": bambu_status.cameras(s),
            }


def save_snapshot(db_path, upload_dir, print_id, jpeg, status, when):
    """Attaches a camera image to the print as a photo. The cover follows COVER_SQL in app.py: a chosen
    cover or an earlier real photo stays, but the camera image beats a slicer/MakerWorld thumbnail."""
    stored = uploads.new_name("jpg")
    name = f"camera-{status}-{when:%Y%m%d-%H%M}.jpg"
    path = os.path.join(upload_dir, stored)
    os.makedirs(upload_dir, exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(jpeg)
    try:
        with connect_db(db_path) as db:
            if db.execute("SELECT 1 FROM prints WHERE id = ?", (print_id,)).fetchone() is None:
                raise LookupError(f"print {print_id} no longer exists")
            file_id = uploads.add_row(db, print_id, "photo", stored, name, len(jpeg))
    except BaseException:
        os.remove(path)
        raise
    thumbs.make(upload_dir, stored)   # logs and carries on when it fails; the app falls back to the original
    return file_id


class PrinterConnection:
    """One MQTT connection with automatic reconnects by paho. It only listens, except for switch_camera()."""

    def __init__(self, cfg, tracker):
        import paho.mqtt.client as mqtt
        self.cfg = cfg
        self.tracker = tracker
        self.topic = f"device/{cfg['serial']}/report"
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"bambu-monitor-{cfg['id']}-{os.getpid()}")
        c.username_pw_set("bblp", cfg["access_code"])
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.verify_mode = ssl.CERT_NONE   # the printer uses a self-signed certificate
        c.tls_set_context(ctx)
        c.reconnect_delay_set(min_delay=2, max_delay=60)
        c.on_connect = self._on_connect
        c.on_disconnect = self._on_disconnect
        c.on_message = self._on_message
        self.client = c

    def start(self):
        log.info("printer %s: connecting to %s:8883", self.cfg["id"], self.cfg["ip"])
        self.client.connect_async(self.cfg["ip"], 8883, keepalive=60)
        self.client.loop_start()

    def stop(self):
        self.client.disconnect()
        self.client.loop_stop()
        self.tracker.connected = False

    def switch_camera(self, camera_id):
        """The one command Bambu Monitor sends: which camera feeds the printer's live view (as Bambu Studio does it).
        True when it went out; the printer's next report shows the result."""
        if not self.tracker.connected:
            return False
        request = {"camera": {"command": "change_liveview_cam_idx", "sequence_id": str(int(time.time())),
                              "camera_id": camera_id, "peer_name": "studio", "version": 1}}
        info = self.client.publish(f"device/{self.cfg['serial']}/request", json.dumps(request), qos=0)
        log.info("printer %s: live view switched to camera %s", self.cfg["id"], camera_id)
        return info.rc == 0

    def _on_connect(self, client, _u, _flags, reason, _props=None):
        if reason.is_failure:
            log.warning("printer %s: connection refused (%s)", self.cfg["id"], reason)
            return
        log.info("printer %s: connected", self.cfg["id"])
        self.tracker.connected = True
        client.subscribe(self.topic, qos=0)

    def _on_disconnect(self, _c, _u, _flags, reason, _props=None):
        self.tracker.connected = False
        log.warning("printer %s: connection lost (%s), retrying…", self.cfg["id"], reason)

    def _on_message(self, _c, _u, msg):
        try:
            payload = json.loads(msg.payload)
        except ValueError:
            return
        try:
            self.tracker.handle(payload)
        except Exception:
            log.exception("printer %s: error while processing a message", self.cfg["id"])


class Supervisor:
    """Periodically reads the printer settings and starts/stops connections."""

    def __init__(self, db_path=DB_PATH):
        self.db_path = db_path
        self.notifier = notify.Notifier(db_path)
        self.connections = {}   # printer_id -> (config key, PrinterConnection)
        self.cfgs = {}          # printer_id -> last read settings
        self.trackers = {}      # printer_id -> PrinterTracker
        self.timelapses = timelapse.Syncer(db_path, UPLOAD_DIR, printing=self.printing)
        self.recorder = recorder.Recorder(db_path, UPLOAD_DIR, FRAMES_DIR, lambda: self.trackers, lambda: self.cfgs)
        self.upkeep = videos.Upkeep(db_path, UPLOAD_DIR)

    def configs(self):
        with connect_db(self.db_path) as db:
            rows = db.execute("SELECT id, name, ip, serial, access_code, bambu_model, camera_type, record_timelapse "
                              "FROM printers WHERE mqtt_enabled = 1 "
                              "AND COALESCE(ip, '') != '' AND COALESCE(serial, '') != '' "
                              "AND COALESCE(access_code, '') != ''").fetchall()
        return {r["id"]: dict(r) for r in rows}

    def sync(self):
        wanted = self.configs()
        self.cfgs = wanted
        for pid in list(self.connections):
            key, conn = self.connections[pid]
            cfg = wanted.get(pid)
            if cfg is None or (cfg["ip"], cfg["serial"], cfg["access_code"]) != key:
                conn.stop()
                del self.connections[pid]
                if cfg is None or cfg["serial"] != key[1]:   # another printer: forget this one's status
                    self.trackers.pop(pid, None)
        for pid, cfg in wanted.items():
            tracker = self.trackers.get(pid)
            if tracker is None:
                tracker = self.trackers[pid] = PrinterTracker(pid, cfg["name"], self.db_path, notifier=self.notifier)
                tracker.snapshotter = lambda print_id, status, pid=pid: self.take_snapshot(pid, print_id, status)
                tracker.photographer = lambda pid=pid: self.picture_now(pid)
                tracker.timelapser = lambda _print_id, pid=pid: self.timelapses.nudge(pid)
                tracker.modeler = lambda pid=pid: self.timelapses.nudge(pid, delay=timelapse.MODEL_DELAY)
            tracker.printer_name = cfg["name"]
            tracker.rtsps = bambu_models.printer_camera(cfg) == bambu_models.RTSPS
            if pid not in self.connections:
                conn = PrinterConnection(cfg, tracker)
                self.connections[pid] = ((cfg["ip"], cfg["serial"], cfg["access_code"]), conn)
                conn.start()
        self.timelapses.set_printers(wanted)

    def printing(self, printer_id):
        """Whether the printer is busy, or may be: nothing is heard from it."""
        tracker = self.trackers.get(printer_id)
        return (tracker is None or not tracker.connected or tracker.gcode_state is None
                or tracker.gcode_state in ACTIVE)

    def live(self):
        return [t.live() for t in list(self.trackers.values())]

    def check(self, printer_id):
        """Tries every connection Bambu Monitor uses with one printer: [{"ok": bool, "text": str}], or None."""
        cfg, tracker = self.cfgs.get(printer_id), self.trackers.get(printer_id)
        if cfg is None or tracker is None:
            return None
        out = []

        def add(ok, text):
            out.append({"ok": bool(ok), "text": text})
        add(tracker.connected, "Status: connected." if tracker.connected else
            "Status: no connection on port 8883. Check the IP address, serial number and access code.")
        route = bambu_models.printer_camera(cfg)
        if route is not None:
            port = camera.RTSP_PORT if route == bambu_models.RTSPS else camera.JPEG_PORT
            if route == bambu_models.RTSPS and bambu_status.liveview_off(tracker.state):
                add(False, "Camera: LAN Only Liveview is off on the printer.")
            else:
                try:
                    socket.create_connection((cfg["ip"], port), timeout=5).close()
                    add(True, f"Camera: reachable on port {port}.")
                except OSError:
                    add(False, f"Camera: port {port} does not answer.")
        try:
            with timelapse.Storage(cfg["ip"], cfg["access_code"], timeout=10) as st:
                try:
                    n = sum(timelapse.is_video(name) for name in st.list(timelapse.REMOTE_DIR))
                    add(True, f"Storage: {n} timelapse{'s' if n != 1 else ''} on the printer.")
                except ftplib.error_perm:
                    add(False, "Storage: no timelapse folder. Is a USB stick or SD card in the printer?")
        except ftplib.all_errors as e:
            add(False, f"Storage: no connection on port {timelapse.PORT} ({camera.redact(e, cfg['access_code'])}).")
        if internal.supported(cfg):
            try:
                with internal.Storage(cfg["ip"], cfg["access_code"], timeout=10) as st:
                    n = len(st.timelapses())
                    add(True, f"Internal storage: {n} timelapse{'s' if n != 1 else ''} on the printer.")
            except OSError as e:
                add(False, f"Internal storage: cannot be read ({camera.redact(e, cfg['access_code'])}).")
        return out

    def take_snapshot(self, printer_id, print_id, status):
        """Camera image in the background, so MQTT processing does not wait. Returns a function that waits for
        the image: a second connection for the notification could break the first one."""
        cfg = self.cfgs.get(printer_id)
        if cfg is None:
            return None
        shot = Future()
        threading.Thread(target=self._snapshot_worker, args=(cfg, print_id, status, shot),
                         daemon=True, name=f"snapshot-{print_id}").start()
        return lambda: shot.result(camera.SNAPSHOT_TIMEOUT + 10)

    def picture_now(self, printer_id):
        """What the camera of a printer shows now, as a JPEG, or None."""
        jpeg = self.recorder.picture(printer_id)
        cfg, tracker = self.cfgs.get(printer_id), self.trackers.get(printer_id)
        if jpeg or cfg is None or tracker is None:
            return jpeg
        route = bambu_models.printer_camera(cfg)
        if route is None or (route == bambu_models.RTSPS and bambu_status.liveview_off(tracker.state)):
            return None
        return camera.grab_snapshot(cfg["ip"], cfg["access_code"], route=route)

    def _snapshot_worker(self, cfg, print_id, status, shot=None):
        try:
            route = bambu_models.printer_camera(cfg)
            if route is None:
                log.info("printer %s: no camera, so no camera image for print %s", cfg["id"], print_id)
                return
            tracker = self.trackers.get(cfg["id"])
            if route == bambu_models.RTSPS and tracker is not None and tracker.live().get("liveview_off"):
                log.warning("printer %s: no camera image for print %s: LAN Only Liveview is off on the printer",
                            cfg["id"], print_id)
                return
            jpeg = camera.grab_snapshot(cfg["ip"], cfg["access_code"], route=route)
            if shot is not None:
                shot.set_result(jpeg)
            file_id = save_snapshot(self.db_path, UPLOAD_DIR, print_id, jpeg, status, now_local())
            log.info("printer %s: camera image for print %s saved (file %s)", cfg["id"], print_id, file_id)
        except Exception as e:
            log.warning("printer %s: camera image for print %s failed: %s",
                        cfg["id"], print_id, camera.redact(e, cfg["access_code"]))
        finally:
            if shot is not None and not shot.done():
                shot.set_result(None)

    def tick(self):
        try:
            self.sync()
        except Exception:
            log.exception("reading the printer settings failed")
        try:
            maintenance.check_and_notify(self.db_path, self.notifier.deliver)
        except Exception:
            log.exception("checking maintenance failed")
        try:
            self.check_spools()
        except Exception:
            log.exception("checking the filament failed")

    def switch_camera(self, printer_id, camera_id):
        """Only to a camera the printer itself offers. True when the command went out."""
        tracker, (_key, conn) = self.trackers.get(printer_id), self.connections.get(printer_id, (None, None))
        if tracker is None or conn is None:
            return False
        with tracker.lock:
            offered = bambu_status.cameras(tracker.state)
        if not offered or camera_id not in [c["id"] for c in offered["choices"]]:
            return False
        return conn.switch_camera(camera_id)

    def check_spools(self):
        """One message when a spool runs low; a spool that is refilled can be reported again."""
        cfg = self.notifier.settings()
        if not notify.enabled(cfg, "filament"):
            return
        limit = notify.low_percent(cfg)
        for tracker in list(self.trackers.values()):
            spools = tracker.spools()
            low = {f"low_spool_{n}": text for n, (text, remain) in spools.items() if remain <= limit}
            new = {key: text for key, text in low.items() if cfg.get(key) != "1"}
            values = {key: "0" for key in (f"low_spool_{n}" for n in spools) if key not in low and cfg.get(key) == "1"}
            if new and self.notifier.deliver("filament", f"Filament low: {tracker.printer_name}", "\n".join(new.values()),
                                             tags=["warning"], path="/"):
                values.update(dict.fromkeys(new, "1"))
            if values:
                with connect_db(self.db_path) as db:
                    notify.save_settings(db, values)

    def run(self):
        self.timelapses.start()   # first: removes half-written files of the previous run
        self.recorder.start()
        threading.Thread(target=self._keep_up, daemon=True, name="videos").start()
        while True:
            self.tick()
            time.sleep(RELOAD_SECONDS)


    def _keep_up(self):
        while True:
            try:
                self.upkeep.run()
            except Exception:
                log.exception("converting videos failed")
            time.sleep(20)


def serve_live(supervisor, host=LIVE_HOST, port=LIVE_PORT):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            """GET /live: the status of all printers. GET /picture/<printer id>: the camera image of a recorded print."""
            picture = re.fullmatch(r"/picture/(\d{1,9})", self.path)
            body = None
            if picture:
                body = supervisor.recorder.picture(int(picture[1]))
            elif self.path.split("?")[0] == "/live":
                body = json.dumps({"printers": supervisor.live()}).encode()
            if body is None:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg" if picture else "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            """POST /timelapse?printer=<id>[&print=<id>]: look for timelapses on that printer now.
            POST /check?printer=<id>: try the connections with that printer.
            POST /camera?printer=<id>&camera=<id>: show that camera in the printer's live view."""
            url = urllib.parse.urlsplit(self.path)
            args = urllib.parse.parse_qs(url.query)
            try:
                printer_id = int(args["printer"][0])
                print_id = int(args["print"][0]) if "print" in args else None
                camera_id = int(args["camera"][0]) if url.path == "/camera" else None
            except (KeyError, ValueError):
                printer_id = None
            if url.path not in ("/timelapse", "/check", "/camera") or printer_id is None:
                self.send_error(404)
                return
            if url.path == "/camera":
                answer = {"switched": supervisor.switch_camera(printer_id, camera_id)}
            elif url.path == "/check":
                answer = {"checks": supervisor.check(printer_id)}
            else:
                answer = {"planned": supervisor.timelapses.nudge(printer_id, delay=0, print_id=print_id)}
            body = json.dumps(answer).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer((host, port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True, name="live-http").start()
    log.info("live status at http://%s:%d/live", host, port)
    return server


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    init_db()   # makes sure the tables/columns exist
    sup = Supervisor()
    serve_live(sup)
    sup.run()


if __name__ == "__main__":
    main()
