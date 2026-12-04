"""Timelapse videos: fetched from the printer's storage and attached to the print they belong to.

The transfer follows bambu-timelapse-sync (https://github.com/pmaxhogan/bambu-timelapse-sync, MIT):
the printer serves its storage over implicit FTPS on port 990 (user `bblp`, password = access code,
self-signed certificate), the same service Bambu Studio's Device → Storage panel uses. From there:

- a file that is still being written is recognised by its size changing between two listings, not
  by its timestamp, which the printer does not keep reliably;
- a download only counts when its size matches the listing, and only then may the file be removed
  from the printer (off by default: Bambu Monitor changes nothing on the printer unless asked to);
- the printer allows only a few FTP sessions, so one pass uses one connection.

What is different here: a video is not filed by date but attached to a print. The printer names a
timelapse after the moment the recording started (video_2026-04-24_13-12-25.mp4, in the printer's
own clock), so a file belongs to the print whose start is nearest. Every file ever seen on a printer
is remembered in the `timelapses` table: one that was downloaded is never fetched again (also not
after its video or its print was deleted here), and one that belongs to no known print is skipped.

Newer printers can also keep timelapses on their internal storage, which FTPS does not show (internal.py).
Both places are searched. Internal videos carry the task number of their print, so those need no guessing.
The sliced model file of a print is fetched too, as soon as the print runs (the live 3D view needs it): from the
internal storage on printers that hand it out, else from the stick, where a printer can be told to keep a copy.

The listener runs this: it knows when a print ends and whether the printer is busy.
"""
import ftplib
import json
import logging
import os
import re
import socket
import ssl
import threading
import time
from collections import namedtuple
from contextlib import contextmanager
from datetime import datetime, timedelta

import camera
import internal
import maintenance
import notify
import uploads
import videos
from db import connect, env_number

PORT = 990
USER = "bblp"
REMOTE_DIR = os.environ.get("TIMELAPSE_DIR", "timelapse").strip("/") or "timelapse"
LOOKBACK = timedelta(hours=env_number("TIMELAPSE_LOOKBACK_HOURS", 48))
SETTLE_SECONDS = env_number("TIMELAPSE_SETTLE_SECONDS", 15)
FTP_TIMEOUT = 30

VIDEO_EXT = uploads.VIDEO_EXT
KIND = videos.TIMELAPSE                 # files.kind of a stored video

# Settings (table `settings`, changed on the Settings page). Downloading is on until switched off.
ENABLED = "timelapse_enabled"
DELETE_REMOTE = "timelapse_delete_remote"
MODELS = "models_enabled"

# A recording starts somewhere during the preparation of a print, and the two clocks never agree exactly.
BEFORE_START = timedelta(minutes=20)
AFTER_END = timedelta(minutes=5)
MAX_CLOCK_SHIFT = timedelta(hours=14)   # the widest gap between two time zones
UNSET_CLOCK = timedelta(days=180)       # this far off: the printer does not know the date at all
NOT_RECORDED = timedelta(hours=1)       # how long to look for a video the printer says it did not make

# After a print ends: when to look, in seconds. Afterwards once per SWEEP_SECONDS, for as long as a
# print without a video is younger than LOOKBACK (a printer that switched itself off, for example).
RETRY_SECONDS = (60, 180, 600, 1800)
SWEEP_SECONDS = 3600
MODEL_DIR = "cache"                     # on the stick: copies of the files that were sent to the printer
MODEL_DELAY = 15                        # seconds after a print starts running
MODEL_CLOCK = 600                       # seconds the printer's clock may be ahead when a model file was sent
FIRST_LOOK_SECONDS = 30                 # after the listener starts

log = logging.getLogger("bambu_monitor.timelapse")

# A finished print without a video; times in local time, naive. `file`: its video according to the printer;
# `task`: the number the printer gave the print.
Job = namedtuple("Job", "id name start end file task", defaults=(None, None))


@contextmanager
def _db(db_path):
    db = connect(db_path)
    try:
        yield db
        db.commit()
    finally:
        db.close()


# ---------- the printer's storage ----------

class _ImplicitFTPS(ftplib.FTP_TLS):
    """FTP over TLS from the first byte (ftplib only knows AUTH TLS), with the TLS session of the control
    connection reused for every data connection: the printer answers 522 without it."""

    def connect(self, host="", port=0, timeout=-999, source_address=None):
        if host:
            self.host = host
        if port:
            self.port = port
        if timeout != -999:
            self.timeout = timeout
        sock = socket.create_connection((self.host, self.port), self.timeout)
        self.af = sock.family
        try:
            self.sock = self.context.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise
        self.file = self.sock.makefile("r", encoding=self.encoding)
        self.welcome = self.getresp()
        return self.welcome

    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            conn = self.context.wrap_socket(conn, server_hostname=self.host, session=self.sock.session)
        return conn, size


def parse_listing(text):
    """{name: size} of the regular files in a Unix-style LIST answer."""
    out = {}
    for line in text.splitlines():
        parts = line.split(None, 8)
        if len(parts) == 9 and line.startswith("-") and parts[4].isdigit():
            out[parts[8]] = int(parts[4])
    return out


class Storage:
    """One FTPS session with a printer. Use as a context manager."""

    def __init__(self, host, access_code, timeout=FTP_TIMEOUT):
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE   # the printer uses a self-signed certificate
        self.ftp = _ImplicitFTPS(context=ctx, timeout=timeout)
        try:
            self.ftp.connect(host, PORT)
            self.ftp.login(USER, access_code)
            self.ftp.prot_p()
        except BaseException:
            self.ftp.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()

    def close(self):
        try:
            self.ftp.quit()
        except ftplib.all_errors:
            self.ftp.close()

    def _read(self, cmd, sink, kind):
        self.ftp.voidcmd(f"TYPE {kind}")
        conn = self.ftp.transfercmd(cmd)
        try:
            while True:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                sink(chunk)
            try:   # the printer has closed its side by now; an untidy TLS goodbye is not an error
                conn.unwrap()
            except (OSError, ValueError):
                pass
        finally:
            conn.close()
        self.ftp.voidresp()

    def list(self, directory):
        """{name: size} of the files in a folder. Raises ftplib.error_perm when the folder does not exist."""
        self.ftp.cwd(f"/{directory}")
        data = bytearray()
        self._read("LIST", data.extend, "A")
        return parse_listing(data.decode("utf-8", "replace"))

    def fetch(self, directory, name, dest):
        """Downloads one file to `dest` and returns the number of bytes written."""
        with open(dest, "wb") as fh:
            self._read(f"RETR /{directory}/{name}", fh.write, "I")
            return fh.tell()

    def delete(self, directory, name):
        try:
            self.ftp.delete(f"/{directory}/{name}")
        except ftplib.error_perm:
            return False
        return True


class Videos:
    """The timelapses on a printer, wherever they are: on its USB stick or SD card, or on its internal storage."""

    def __init__(self, stick, inside=None):
        self.stick = stick        # Storage
        self.inside = inside      # internal.Storage, or None
        self.files = {}           # name -> internal.File, of those on the internal storage

    def list(self):
        """{name: size}"""
        try:
            out = {n: s for n, s in self.stick.list(REMOTE_DIR).items() if is_video(n)}
        except ftplib.error_perm as e:
            if str(e)[:3] != "550":
                raise
            out = {}   # no such folder: no stick, or nothing recorded on it yet
        try:
            found = self.inside.timelapses() if self.inside else {}
        except OSError as e:   # the stick can still be read
            log.info("internal storage could not be listed: %s", e)
            found, self.inside = {}, None
        self.files = {n: f for n, f in found.items() if is_video(n) and n not in out}
        return {**{n: f.size for n, f in self.files.items()}, **out}

    def task(self, name):
        """The task number of the print this video was made of, when the printer says so."""
        return self.files[name].task if name in self.files else None

    def fetch(self, name, dest):
        if name in self.files:
            return self.inside.fetch(self.files[name].path, dest)
        return self.stick.fetch(REMOTE_DIR, name, dest)

    def delete(self, name):
        """Removes a video with its preview images."""
        if name in self.files:
            return self.inside.delete(self.files[name].path)
        done = self.stick.delete(REMOTE_DIR, name)
        base = name.rsplit(".", 1)[0]
        for thumb in (f"{base}.jpg", f"{base}_mini.jpg"):
            self.stick.delete(f"{REMOTE_DIR}/thumbnail", thumb)
        return done


# ---------- which file belongs to which print ----------

NAME_TIME = re.compile(r"(\d{4})-(\d{2})-(\d{2})\D(\d{2})-(\d{2})-(\d{2})")


def name_time(name):
    """'video_2026-04-24_13-12-25.mp4' → datetime(2026, 4, 24, 13, 12, 25), the printer's own clock; else None."""
    m = NAME_TIME.search(name)
    if not m:
        return None
    try:
        return datetime(*map(int, m.groups()))
    except ValueError:
        return None


def is_video(name):
    """A plain file name with a video extension. Names come from the printer and end up in FTP commands."""
    return (uploads.ext_of(name) in VIDEO_EXT and not name.startswith(".") and "/" not in name
            and "\\" not in name and name.isprintable())


def match(files, jobs, shift=timedelta(0)):
    """Pairs files ({name: time or None}) with prints: a file goes to the print that was running at the
    file's time and whose start is nearest; every print gets at most one file. `shift` is how far the
    printer's clock is ahead of ours. Returns {name: Job}."""
    pairs = []
    for name, t in files.items():
        if t is None:
            continue
        t -= shift
        for job in jobs:
            if job.start - BEFORE_START <= t <= job.end + AFTER_END:
                pairs.append((abs(t - job.start), name, job))
    out, taken = {}, set()
    for _distance, name, job in sorted(pairs, key=lambda p: (p[0], p[1])):
        if name not in out and job.id not in taken:
            out[name] = job
            taken.add(job.id)
    return out


def clock_shift(files, jobs):
    """The printer's clock compared with ours, in whole half hours, judged by the newest file and the newest
    print: a printer set to another time zone than BAMBU_MONITOR_TZ. None when there is nothing to go by."""
    times = [t for t in files.values() if t is not None]
    if not times or not jobs:
        return None
    half = timedelta(minutes=30)
    shift = round((max(times) - max(jobs, key=lambda j: j.end).start) / half) * half
    return shift if shift and abs(shift) <= MAX_CLOCK_SHIFT else None


def learned_shift(db, printer_id):
    """How far the printer's clock was ahead of ours (whole hours) according to its latest video."""
    hour = timedelta(hours=1)
    rows = db.execute("SELECT t.remote_name, p.started_at FROM timelapses t JOIN prints p ON p.id = t.print_id "
                      "WHERE t.printer_id = ? AND p.started_at IS NOT NULL ORDER BY t.id DESC LIMIT 5", (printer_id,))
    for name, started in rows.fetchall():
        t = name_time(name)
        if t is not None:
            shift = (t - _local(started) + BEFORE_START) // hour * hour   # a recording starts during the preparation
            return shift if abs(shift) <= MAX_CLOCK_SHIFT else timedelta(0)
    return timedelta(0)


def wanted_models(db, printer_id, now, forced=()):
    """Prints that may still get their sliced file from the printer: running, or finished not too long ago, and
    not asked for before. [(id, name, start, whether it is running)]"""
    rows = db.execute("SELECT p.id, p.name, p.started_at, p.finished_at, p.status = 'printing' AS running FROM prints p "
                      "WHERE p.printer_id = ? AND p.started_at IS NOT NULL AND p.model_checked IS NULL "
                      "AND (p.status = 'printing' OR (p.status IN ('succeeded', 'failed') AND p.finished_at IS NOT NULL)) "
                      "AND NOT EXISTS (SELECT 1 FROM files f WHERE f.print_id = p.id AND f.kind = 'model') ORDER BY p.id",
                      (printer_id,)).fetchall()
    out = []
    for r in rows:
        try:
            if r["running"] or r["id"] in forced \
                    or now - datetime.fromisoformat(r["finished_at"]).astimezone(maintenance.TZ) <= LOOKBACK:
                out.append((r["id"], r["name"], datetime.fromisoformat(r["started_at"]).timestamp(), bool(r["running"])))
        except ValueError:
            continue
    return out


def _local(iso):
    return datetime.fromisoformat(iso).astimezone(maintenance.TZ).replace(tzinfo=None)


def pending_prints(db, printer_id, now, forced=()):
    """Finished prints of a printer that never got a video and are young enough to still get one. Prints in
    `forced` (asked for by hand) count whatever their age."""
    rows = db.execute(
        f"""SELECT p.id, p.name, p.started_at, p.finished_at, p.timelapse_file, p.timelapse_on, p.task_id
            FROM prints p
            WHERE p.printer_id = ? AND p.status IN ('succeeded', 'failed')
              AND p.started_at IS NOT NULL AND p.finished_at IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM timelapses t WHERE t.print_id = p.id)
              AND NOT EXISTS (SELECT 1 FROM files f WHERE f.print_id = p.id AND f.kind = '{KIND}')
            ORDER BY p.id""", (printer_id,)).fetchall()
    now = now.astimezone(maintenance.TZ).replace(tzinfo=None)
    jobs = []
    for r in rows:
        try:
            start, end = _local(r["started_at"]), _local(r["finished_at"])
        except ValueError:
            continue
        patience = NOT_RECORDED if r["timelapse_on"] == 0 and not r["timelapse_file"] else LOOKBACK
        if r["id"] in forced or now - end <= patience:
            jobs.append(Job(r["id"], r["name"], start, end, r["timelapse_file"], r["task_id"]))
    return jobs


# ---------- status, shown on the print page ----------

def status_key(printer_id):
    return f"timelapse_status_{printer_id}"


def baseline_key(printer_id):
    return f"timelapse_baseline_{printer_id}"


def load_status(db, printer_id):
    """The outcome of the last look on a printer: {'at': iso time, 'ok': bool, 'text': str}, or None."""
    row = db.execute("SELECT value FROM settings WHERE key = ?", (status_key(printer_id),)).fetchone()
    try:
        status = json.loads(row[0]) if row else None
    except ValueError:
        return None
    return status if isinstance(status, dict) else None


def enabled(settings):
    return settings.get(ENABLED, "1") != "0"


def models_enabled(settings):
    return settings.get(MODELS, "1") != "0"


# ---------- one look on one printer ----------

class Syncer:
    """Fetches the timelapses of finished prints, one printer at a time, in one background thread."""

    def __init__(self, db_path, upload_dir, printing=lambda printer_id: False, storage=Storage,
                 inside=internal.Storage, clock=maintenance.now_local, sleep=time.sleep):
        self.db_path = db_path
        self.upload_dir = upload_dir
        self.printing = printing      # callable(printer_id): whether that printer is busy with a print
        self.storage = storage
        self.inside = inside
        self.clock = clock
        self.sleep = sleep
        self.cfgs = {}                # printer_id -> settings of the printer
        self.plan = {}                # printer_id -> {"due": monotonic time or None, "step": int, "forced": set}
        self.lock = threading.Lock()
        self._thread = None

    # ----- when -----

    def set_printers(self, cfgs):
        """The printers with a live connection (called by the listener every time it re-reads them)."""
        with self.lock:
            for pid in cfgs:
                if pid not in self.plan:   # a new printer, or the listener just started
                    self.plan[pid] = {"due": time.monotonic() + FIRST_LOOK_SECONDS, "step": len(RETRY_SECONDS),
                                      "forced": set()}
            for pid in list(self.plan):
                if pid not in cfgs:
                    del self.plan[pid]
            self.cfgs = dict(cfgs)

    def nudge(self, printer_id, delay=RETRY_SECONDS[0], print_id=None):
        """A print just ended on this printer (or someone asked for it): look soon, then at growing intervals."""
        with self.lock:
            plan = self.plan.setdefault(printer_id, {"due": None, "step": 0, "forced": set()})
            due = time.monotonic() + delay
            plan["due"] = due if plan["due"] is None else min(plan["due"], due)
            plan["step"] = 1
            if print_id is not None:
                plan["forced"].add(print_id)
            return printer_id in self.cfgs

    def start(self):
        self.clean_partials()
        self._thread = threading.Thread(target=self._run, daemon=True, name="timelapse")
        self._thread.start()

    def _run(self):
        while True:
            try:
                self.run_due()
            except Exception:
                log.exception("fetching timelapses failed")
            time.sleep(5)

    def run_due(self, now=None):
        """Looks on every printer whose time has come. Returns the ids of the printers looked at."""
        now = time.monotonic() if now is None else now
        with self.lock:
            due = [(pid, self.cfgs[pid], set(plan["forced"])) for pid, plan in self.plan.items()
                   if plan["due"] is not None and plan["due"] <= now and pid in self.cfgs]
            for pid, _cfg, _forced in due:
                self.plan[pid]["due"] = None   # a new appointment made while we are busy is kept
        for pid, cfg, forced in due:
            try:
                again = self.sync_printer(cfg, forced)
            except Exception:
                log.exception("printer %s: fetching timelapses failed", pid)
                again = True
            try:
                self.sync_models(cfg, forced)
            except Exception:
                log.exception("printer %s: fetching model files failed", pid)
            with self.lock:
                plan = self.plan.get(pid)
                if plan is None:
                    continue
                plan["forced"] -= forced
                if plan["due"] is not None or not again:
                    continue
                if plan["step"] < len(RETRY_SECONDS):
                    plan["due"] = time.monotonic() + RETRY_SECONDS[plan["step"]]
                    plan["step"] += 1
                else:
                    plan["due"] = time.monotonic() + SWEEP_SECONDS
        return [pid for pid, _cfg, _forced in due]

    def clean_partials(self):
        """Half-finished downloads of a listener that was stopped."""
        try:
            names = os.listdir(self.upload_dir)
        except OSError:
            return
        for name in names:
            if name.endswith(".part"):
                videos.unlink(os.path.join(self.upload_dir, name))

    # ----- what -----

    def sync_printer(self, cfg, forced=()):
        """One look on one printer. Returns whether to come back (prints still without a video, or the
        printer could not be read)."""
        pid = cfg["id"]
        with _db(self.db_path) as db:
            settings = notify.load_settings(db)
            if not enabled(settings):
                return False
            jobs = pending_prints(db, pid, self.clock(), forced)
            first = settings.get(baseline_key(pid)) != "1"
            # asked for by hand: also files that were skipped before
            known = {r[0] for r in db.execute("SELECT remote_name FROM timelapses WHERE printer_id = ? "
                                              "AND NOT (? AND state = 'ignored' AND print_id IS NULL)", (pid, bool(forced)))}
            skipped = {r[0] for r in db.execute("SELECT remote_name FROM timelapses WHERE printer_id = ?", (pid,))} - known
            shift = learned_shift(db, pid)
            running = db.execute("SELECT MAX(started_at) FROM prints WHERE printer_id = ? AND status = 'printing'",
                                 (pid,)).fetchone()[0]
        if not jobs and not first:
            return False   # nothing is waiting: leave the printer alone
        printing = bool(self.printing(pid))
        delete_remote = settings.get(DELETE_REMOTE) == "1"
        try:
            saved, waiting = self._look(cfg, jobs, known, skipped, shift, _local(running) if printing and running else None,
                                        first, printing, delete_remote)
        except ftplib.error_perm as e:
            text = ("The printer refused the access code." if str(e)[:3] == "530"
                    else f"The printer refused: {camera.redact(e, cfg['access_code'])}")
            self._status(pid, False, text)
            log.warning("printer %s: %s", pid, text)
            return True
        except ftplib.all_errors as e:
            text = f"The printer's storage could not be read: {camera.redact(e, cfg['access_code'])}"
            self._status(pid, False, text)
            log.warning("printer %s: %s", pid, text)
            return True
        if saved:
            text = f"{saved} timelapse{'s' if saved != 1 else ''} saved."
        elif waiting:
            text = "The printer is still writing the timelapse; Bambu Monitor looks again shortly."
        elif jobs:
            text = "No timelapse of this printer's recent prints was found on the printer."
        else:
            text = "Nothing new on the printer."
        self._status(pid, True, text)
        return len(jobs) > saved or (first and printing)

    def _look(self, cfg, jobs, known, skipped, shift, running, first, printing, delete_remote):
        """`shift`: how far the printer's clock is ahead; `running`: start of the print that is running now."""
        pid = cfg["id"]
        saved = waiting = 0
        with self.storage(cfg["ip"], cfg["access_code"]) as stick, self._internal(cfg) as inside:
            st = Videos(stick, inside)
            listing = st.list()
            unseen = {n: name_time(n) for n in listing if n not in known}
            found = {j.file: j for j in jobs if j.file in unseen}   # the printer said so itself
            by_task = {j.task: j for j in jobs if j.task and j.file not in found}
            for name in sorted(unseen):
                if name not in found and st.task(name) in by_task:
                    found[name] = by_task.pop(st.task(name))
            # what is left to match by time; a video with the task number of another print is not
            loose = {n: t for n, t in unseen.items() if n not in found and not st.task(n)}
            jobs = [j for j in jobs if not j.file]
            for s in dict.fromkeys((shift, timedelta(0))):
                taken = {j.id for j in found.values()}
                found.update(match({n: t for n, t in loose.items() if n not in found and not (
                    running and t is not None and t - s >= running)}, [j for j in jobs if j.id not in taken], s))
            if jobs and not printing and not first:
                found.update(self._match_by_guess(pid, {n: t for n, t in loose.items() if n not in skipped}, jobs, found))
            if found:
                self.sleep(SETTLE_SECONDS)
                settled = st.list()
                for name, job in sorted(found.items()):
                    size = listing[name]
                    if not size or settled.get(name) != size:
                        log.info("printer %s: %s is still being written; left for the next look", pid, name)
                        waiting += 1
                        continue
                    if not self._download(st, pid, name, size, job):
                        continue
                    saved += 1
                    if delete_remote:
                        self._free(st, pid, name)
            if not printing:
                # Whatever is left belongs to no print Bambu Monitor knows (a backlog from before, a print the
                # listener missed). While the printer is busy the rest may still be the running print's.
                self._remember(pid, {n: listing[n] for n in unseen if n not in found}, first)
        return saved, waiting

    def _match_by_guess(self, pid, unseen, jobs, found):
        """For the newest print, when the file names alone did not give it a video: the printer's clock may
        be in another time zone, or not set at all. Not on the first look at a printer and not while it is
        printing: only then is everything unknown on the card certain to be new and complete."""
        taken = {j.id for j in found.values()}
        rest_jobs = [j for j in jobs if j.id not in taken]
        rest_files = {n: t for n, t in unseen.items() if n not in found}
        newest = max(jobs, key=lambda j: j.end)
        if newest.id in taken or not rest_files:
            return {}
        shift = clock_shift(rest_files, rest_jobs)
        extra = match(rest_files, rest_jobs, shift) if shift else {}
        if extra:
            log.info("printer %s: its clock is %s away from BAMBU_MONITOR_TZ (%s); matched %d timelapse(s) with that "
                     "difference", pid, shift, maintenance.TZ.key, len(extra))
        elif len(rest_files) == 1 and self._plausible(next(iter(rest_files.values())), newest):
            name = next(iter(rest_files))
            log.info("printer %s: %s is the only new timelapse; attached to the last print (%s) although the "
                     "times do not match", pid, name, newest.id)
            extra = {name: newest}
        return extra

    @staticmethod
    def _plausible(t, job):
        """Not a video of days ago, unless the printer has no idea of the date."""
        gap = None if t is None else abs(t - job.start)
        return gap is None or gap <= MAX_CLOCK_SHIFT or gap > UNSET_CLOCK

    def _download(self, st, pid, name, size, job):
        """Downloads one video and attaches it to its print. False when the download was incomplete or the
        print is gone."""
        stored = uploads.new_name(uploads.ext_of(name))
        path = os.path.join(self.upload_dir, stored)
        part = path + ".part"
        os.makedirs(self.upload_dir, exist_ok=True)
        try:
            got = st.fetch(name, part)
            if got != size or os.path.getsize(part) != size:
                log.warning("printer %s: incomplete download of %s (%s of %s bytes); left on the printer",
                            pid, name, got, size)
                return False
            os.replace(part, path)
        finally:
            videos.unlink(part)
        try:
            with _db(self.db_path) as db:
                if db.execute("SELECT 1 FROM prints WHERE id = ?", (job.id,)).fetchone() is None:
                    raise LookupError
                uploads.add_row(db, job.id, KIND, stored, name, size)
                self._record(db, pid, name, size, job.id, "downloaded")
        except LookupError:   # deleted while we were downloading: its video is not wanted either
            videos.unlink(path)
            with _db(self.db_path) as db:
                self._record(db, pid, name, size, None, "ignored")
            log.info("printer %s: print %s was deleted; %s is not kept", pid, job.id, name)
            return False
        except BaseException:
            videos.unlink(path)
            raise
        log.info("printer %s: timelapse %s (%s bytes) saved with print %s", pid, name, size, job.id)
        return True

    def _free(self, st, pid, name):
        """Removes a downloaded and verified video from the printer."""
        if st.delete(name):
            log.info("printer %s: %s removed from the printer", pid, name)
        else:
            log.warning("printer %s: the printer refused to delete %s", pid, name)

    @contextmanager
    def _internal(self, cfg):
        """A session with the printer's internal storage, or None when it has none that can be read."""
        session = None
        if internal.supported(cfg):
            try:
                session = self.inside(cfg["ip"], cfg["access_code"])
            except OSError as e:
                log.info("printer %s: no internal storage: %s", cfg["id"], camera.redact(e, cfg["access_code"]))
        try:
            yield session
        finally:
            if session is not None:
                session.close()

    # ----- sliced model files -----

    def sync_models(self, cfg, forced=()):
        """Attaches the sliced file to prints, on printers that hand it out. A finished print is looked up once,
        so a file that is deleted here stays deleted. Returns the number of files saved."""
        pid, saved = cfg["id"], 0
        with _db(self.db_path) as db:
            if not models_enabled(notify.load_settings(db)):
                return 0
            prints = wanted_models(db, pid, self.clock(), forced)
        if not prints:
            return 0
        with self._internal(cfg) as st:
            if st is None:
                return 0   # not reachable: these prints are looked up at a next look
            try:
                models, direct = st.models()
                for print_id, name, started, running in prints:
                    model = f"{name}.gcode.3mf"
                    f = models.get(model)
                    got = 0
                    # a later print of the same name may have replaced the file with another version
                    if f is not None and f.size and f.time <= started + MODEL_CLOCK:
                        if direct:
                            got = self._download_model(lambda dest, f=f: st.fetch(f.path, dest), pid, print_id, model, f)
                        else:
                            got = self._copy_on_stick(cfg, print_id, model, f)
                    saved += got
                    if got or not running:   # a running print is looked up again when it ends
                        with _db(self.db_path) as db:
                            db.execute("UPDATE prints SET model_checked = 1 WHERE id = ?", (print_id,))
            except ftplib.all_errors as e:
                log.warning("printer %s: fetching model files failed: %s", pid, camera.redact(e, cfg["access_code"]))
        return saved

    def _copy_on_stick(self, cfg, print_id, name, f):
        """The P2S refuses to send a model file, but can be set to store the files it receives on its stick too. An
        older file of the same name may be left there, so only one with the size of the printer's own counts."""
        with self.storage(cfg["ip"], cfg["access_code"]) as stick:
            try:
                found = stick.list(MODEL_DIR).get(name)
            except ftplib.error_perm as e:
                if str(e)[:3] != "550":
                    raise
                return 0   # no such folder
            if found != f.size:
                return 0
            return self._download_model(lambda dest: stick.fetch(MODEL_DIR, name, dest), cfg["id"], print_id, name, f)

    def _download_model(self, fetch, pid, print_id, name, f):
        stored = uploads.new_name("3mf")
        path = os.path.join(self.upload_dir, stored)
        part = path + ".part"
        os.makedirs(self.upload_dir, exist_ok=True)
        try:
            if fetch(part) != f.size:
                raise internal.Error(f"incomplete download of {name}")
            os.replace(part, path)
        finally:
            videos.unlink(part)
        try:
            with _db(self.db_path) as db:
                if db.execute("SELECT 1 FROM prints WHERE id = ?", (print_id,)).fetchone() is None:
                    raise LookupError
                uploads.add_row(db, print_id, "model", stored, uploads.clean_name(name, "3mf"), f.size)
        except LookupError:   # deleted while we were downloading
            videos.unlink(path)
            return 0
        except BaseException:
            videos.unlink(path)
            raise
        log.info("printer %s: model file %s (%s bytes) saved with print %s", pid, name, f.size, print_id)
        return 1

    def _record(self, db, pid, name, size, print_id, state):
        db.execute("INSERT INTO timelapses (printer_id, remote_name, size, print_id, state, seen_at) "
                   "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(printer_id, remote_name) DO UPDATE SET "
                   "size = excluded.size, print_id = excluded.print_id, state = excluded.state "
                   "WHERE timelapses.state = 'ignored' AND excluded.state = 'downloaded'",
                   (pid, name, size, print_id, state, self.clock().isoformat()))

    def _remember(self, pid, files, first):
        with _db(self.db_path) as db:
            for name, size in files.items():
                self._record(db, pid, name, size, None, "ignored")
            if first:
                notify.save_settings(db, {baseline_key(pid): "1"})
        if files:
            log.info("printer %s: %d timelapse(s) on the printer belong to no print in Bambu Monitor; skipped",
                     pid, len(files))

    def _status(self, pid, ok, text):
        value = json.dumps({"at": self.clock().isoformat(), "ok": bool(ok), "text": text})
        try:
            with _db(self.db_path) as db:
                notify.save_settings(db, {status_key(pid): value})
        except Exception:
            log.exception("printer %s: storing the timelapse status failed", pid)
