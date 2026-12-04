"""Bambu Monitor's own timelapse: pictures from the printer's camera during a print, made into a video afterwards.

When to take a picture: at every layer change (the printer reports its layer about once a second), and in
between at regular moments when the print has few layers, so that a video has about FRAMES pictures. A
print with more layers than that gets one per layer and so a longer video.

The printer does not say where the toolhead is, so it would be somewhere else in every picture. For every
moment several pictures are therefore kept, each with a tiny grey version of itself, and only at the end is
the sequence chosen in which as little as possible changes from one picture to the next.

Everything is kept in DATA_DIR/frames/<print id>: a restart of the listener continues where it was.
"""
import logging
import operator
import os
import re
import shutil
import subprocess
import threading
import time
from collections import deque

import bambu_models
import bambu_status
import camera
import uploads
import videos
from db import connect

FPS = 30
FRAMES = 15 * FPS          # a video lasts 15 seconds, or longer with more layers than this
CHOICES = 8                # pictures kept per moment
HISTORY = 24               # pictures held in memory between two moments
MIN_FREE = 2 * 1024 ** 3   # bytes of disk space to leave alone
MIN_FRAMES = 15            # less is not worth a video
HOLD_SECONDS = 1.5         # the last picture stays this long
SIG_W, SIG_H = 64, 36
RETRY_SECONDS = (5, 15, 30, 60)
FRAME_NAME = re.compile(r"(\d{6})-(\d)\.jpg")

log = logging.getLogger("bambu_monitor.recorder")


# ---------- which moments ----------

class Planner:
    """Decides when a picture is due."""

    def __init__(self, taken=0):
        self.taken = taken      # moments that already have pictures (after a restart)
        self.extra = None       # of those, how many were between two layer changes
        self.layer = None
        self.last = None        # time of the last moment

    def due(self, now, layer, total, remaining_s):
        layer, total = layer or 0, total or 0
        if self.extra is None:
            self.extra = max(0, self.taken - layer)
        if layer != self.layer:
            self.layer, self.last = layer, now
            return True
        left = FRAMES - total - self.extra
        if left <= 0 or now - self.last < max(1.0, (remaining_s or 0) / left):
            return False
        self.extra, self.last = self.extra + 1, now
        return True


# ---------- which picture ----------

def difference(a, b):
    """How much two grey pictures differ."""
    return sum(map(abs, map(operator.sub, a, b)))


def spread(frames, n):
    """At most n of the (jpeg, signature) frames, as different from each other as possible."""
    if len(frames) <= n:
        return list(frames)
    if any(sig is None for _jpeg, sig in frames):
        return [frames[-1]]
    chosen = [len(frames) - 1]
    dist = [difference(f[1], frames[-1][1]) for f in frames]
    while len(chosen) < n:
        i = max(range(len(frames)), key=dist.__getitem__)
        chosen.append(i)
        dist = [min(d, difference(f[1], frames[i][1])) for d, f in zip(dist, frames)]
    return [frames[i] for i in sorted(set(chosen))]


def steadiest(moments):
    """For every moment a list of signatures → for every moment the index to use, so that the total
    difference between neighbours is as small as possible (shortest path)."""
    if not moments:
        return []
    cost, back = [0] * len(moments[0]), []
    for prev, cur in zip(moments, moments[1:]):
        step = []
        for sig in cur:
            options = [c + (difference(sig, p) if sig and p else 0) for c, p in zip(cost, prev)]
            best = min(range(len(options)), key=options.__getitem__)
            step.append((options[best], best))
        cost = [c for c, _ in step]
        back.append([b for _, b in step])
    i = min(range(len(cost)), key=cost.__getitem__)
    path = [i]
    for links in reversed(back):
        i = links[i]
        path.append(i)
    return path[::-1]


# ---------- pictures from the camera ----------

class Source:
    """(jpeg, signature) of the camera, about one a second. Iterate; stop() from another thread ends it."""

    def __init__(self, ip, access_code, route):
        self.ip, self.code, self.route = ip, access_code, route
        self.proc = self.stream = None
        self.stopped = False

    def command(self, sig_fd):
        # only the key frames are decoded: one a second, for a few percent of one core
        return ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-rtsp_transport", "tcp",
                "-timeout", str(camera.SOCKET_TIMEOUT_US), "-skip_frame", "nokey",
                "-i", camera.rtsp_url(self.ip, self.code), "-an",
                "-filter_complex", f"[0:v]split[a][b];[b]scale={SIG_W}:{SIG_H}:flags=area,format=gray[g]",
                "-map", "[a]", "-fps_mode", "passthrough", "-q:v", "3", "-flush_packets", "1", "-f", "mjpeg", "pipe:1",
                "-map", "[g]", "-fps_mode", "passthrough", "-flush_packets", "1", "-f", "rawvideo", f"pipe:{sig_fd}"]

    def __iter__(self):
        if self.route == bambu_models.TCP6000:
            with camera.JpegStream(self.ip, self.code) as self.stream:
                for jpeg in self.stream.frames():
                    yield jpeg, None
            return
        r, w = os.pipe()
        try:
            self.proc = subprocess.Popen(self.command(w), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                         stderr=subprocess.DEVNULL, pass_fds=(w,))
        except BaseException:
            os.close(r)
            raise
        finally:
            os.close(w)
        parser, begun = camera.FrameParser(), False
        with os.fdopen(r, "rb") as sigs:
            try:
                while not self.stopped:
                    data = camera.read_output(self.proc, begun)
                    if not data:
                        return
                    begun = True
                    for jpeg in parser.feed(data):
                        sig = sigs.read(SIG_W * SIG_H)
                        if len(sig) < SIG_W * SIG_H:
                            return
                        yield jpeg, sig
            finally:
                camera._stop(self.proc)

    def stop(self):
        self.stopped = True
        proc, stream = self.proc, self.stream
        if proc is not None and proc.poll() is None:
            proc.terminate()
        if stream is not None:
            stream.close()


class Session:
    """Takes the pictures of one print, in its own thread. `progress()` gives the state of the printer:
    {"print_id", "state", "stage", "layer", "total", "remaining_s", "liveview_off"}."""

    def __init__(self, print_id, cfg, folder, progress, source=Source, clock=time.monotonic):
        self.print_id, self.cfg, self.folder, self.progress = print_id, cfg, folder, progress
        self.source, self.clock = source, clock
        self.ended = threading.Event()
        self.current = None
        self.full = False
        taken = {m.group(1) for m in map(FRAME_NAME.fullmatch, _names(folder)) if m}
        self.next = max(map(int, taken), default=-1) + 1
        self.planner = Planner(len(taken))
        self.begun = bool(taken)
        self.recent = deque(maxlen=HISTORY)
        self.latest = (None, 0.0)   # the newest picture, whether it is kept or not, and when it came
        self.thread = threading.Thread(target=self._run, daemon=True, name=f"recorder-{print_id}")

    def start(self):
        self.thread.start()

    def stop(self):
        self.ended.set()
        source = self.current
        if source is not None:
            source.stop()

    def _run(self):
        tries = 0
        while not self.ended.is_set():
            if not self.progress()["liveview_off"]:
                self.current = self.source(self.cfg["ip"], self.cfg["access_code"],
                                           bambu_models.printer_camera(self.cfg))
                try:
                    for jpeg, sig in self.current:
                        if self.ended.is_set():
                            break
                        tries = 0
                        self.frame(jpeg, sig)
                except Exception as e:
                    log.warning("print %s: camera: %s", self.print_id, camera.redact(e, self.cfg["access_code"]))
            self.ended.wait(RETRY_SECONDS[min(tries, len(RETRY_SECONDS) - 1)])
            tries += 1
        try:
            self.save()   # the last pictures: the finished print
        except OSError as e:
            log.warning("print %s: storing pictures failed: %s", self.print_id, e)

    def frame(self, jpeg, sig):
        self.latest = (jpeg, self.clock())
        p = self.progress()
        if p["print_id"] != self.print_id or p["state"] != "RUNNING":
            return
        if not self.begun:   # not the heating and levelling before the first layer
            self.begun = p["stage"] in (None, 0) and bool(p["layer"])
            if not self.begun:
                return
        self.recent.append((jpeg, sig))
        if self.planner.due(self.clock(), p["layer"], p["total"], p["remaining_s"]):
            self.save()

    def save(self):
        """Keeps a choice of the pictures since the last moment."""
        if not self.recent:
            return
        os.makedirs(self.folder, exist_ok=True)
        if shutil.disk_usage(self.folder).free < MIN_FREE:
            if not self.full:
                log.warning("print %s: the disk is almost full, so no more timelapse pictures are stored", self.print_id)
            self.full = True
            self.recent.clear()
            return
        for i, (jpeg, sig) in enumerate(spread(list(self.recent), CHOICES)):
            base = os.path.join(self.folder, f"{self.next:06d}-{i}")
            if sig is not None:
                with open(base + ".sig", "wb") as fh:
                    fh.write(sig)
            with open(base + ".jpg", "wb") as fh:
                fh.write(jpeg)
        self.next += 1
        self.recent.clear()


def _names(folder):
    try:
        return os.listdir(folder)
    except OSError:
        return []


def choose(folder):
    """The pictures for the video, in order."""
    moments = {}
    for name in sorted(_names(folder)):
        m = FRAME_NAME.fullmatch(name)
        if m:
            try:
                with open(os.path.join(folder, name[:-4] + ".sig"), "rb") as fh:
                    sig = fh.read()
            except OSError:
                sig = None
            moments.setdefault(m.group(1), []).append((name, sig if sig and len(sig) == SIG_W * SIG_H else None))
    groups = [moments[k] for k in sorted(moments)]
    return [g[i][0] for g, i in zip(groups, steadiest([[sig for _n, sig in g] for g in groups]))]


def make_video(folder, dst):
    """Makes the video of the pictures in a folder. Returns the number of pictures used, 0 when it failed."""
    names = choose(folder)
    if len(names) < MIN_FRAMES:
        return 0
    listing = os.path.join(folder, "list.txt")
    with open(listing, "w") as fh:
        fh.writelines(f"file '{n}'\nduration {1 / FPS:.6f}\n" for n in names)
    ok = videos.run_ffmpeg(["-f", "concat", "-safe", "0", "-i", listing,
                            "-vf", f"fps={FPS},scale=trunc(iw/2)*2:trunc(ih/2)*2:out_range=tv,"
                                   f"tpad=stop_mode=clone:stop_duration={HOLD_SECONDS}",
                            *videos.H264, "-crf", "21"], dst, 3600, "mp4")
    return len(names) if ok else 0


class Recorder:
    """Starts and stops the sessions, and makes the videos of prints that have ended."""

    def __init__(self, db_path, upload_dir, frames_dir, trackers, cfgs, source=Source):
        self.db_path, self.upload_dir, self.frames_dir = db_path, upload_dir, frames_dir
        self.trackers, self.cfgs = trackers, cfgs      # callables: {printer_id: tracker}, {printer_id: settings}
        self.source = source
        self.sessions = {}                             # print_id -> Session
        self.lock = threading.Lock()

    def start(self):
        for target, seconds, name in ((self.follow, 2, "recorder"), (self.finish, 10, "recorder-video")):
            threading.Thread(target=self._loop, args=(target, seconds), daemon=True, name=name).start()

    def _loop(self, target, seconds):
        while True:
            try:
                target()
            except Exception:
                log.exception("recording timelapses failed")
            time.sleep(seconds)

    def follow(self):
        """One session for every print that is running now."""
        wanted = {}
        for pid, tracker in list(self.trackers().items()):
            cfg = self.cfgs().get(pid)
            p = tracker.progress()
            if (cfg and cfg.get("record_timelapse") and p["print_id"] is not None
                    and p["state"] in ("PREPARE", "RUNNING", "PAUSE") and bambu_models.printer_camera(cfg)):
                wanted[p["print_id"]] = (cfg, tracker)
        with self.lock:
            for print_id in set(self.sessions) - set(wanted):
                self.sessions[print_id].stop()
                if not self.sessions[print_id].thread.is_alive():
                    del self.sessions[print_id]
            for print_id in set(wanted) - set(self.sessions):
                cfg, tracker = wanted[print_id]
                session = Session(print_id, cfg, self.folder(print_id), tracker.progress, self.source)
                self.sessions[print_id] = session
                session.start()

    def picture(self, printer_id):
        """What the camera of a printer shows now, when a print on it is being recorded; else None."""
        for s in list(self.sessions.values()):
            jpeg, at = s.latest
            if s.cfg["id"] == printer_id and jpeg and s.clock() - at <= camera.SILENT_SECONDS:
                return jpeg
        return None

    def folder(self, print_id):
        return os.path.join(self.frames_dir, str(print_id))

    def finish(self):
        """Makes the videos. Also of prints that ended while the listener was not running."""
        for name in _names(self.frames_dir):
            with self.lock:
                if not name.isdigit() or int(name) in self.sessions:
                    continue
            db = connect(self.db_path)
            try:
                row = db.execute("SELECT * FROM prints WHERE id = ?", (int(name),)).fetchone()
            finally:
                db.close()
            if row is not None and row["status"] == "printing":
                continue   # the listener just started, or the printer is out of reach for a moment
            if row is not None:
                self.store(row)
            shutil.rmtree(self.folder(int(name)), ignore_errors=True)

    def store(self, row):
        started = time.monotonic()
        stored = uploads.new_name("mp4")
        path = os.path.join(self.upload_dir, stored)
        used = make_video(self.folder(row["id"]), path)
        if not used:
            log.info("print %s: no Bambu Monitor timelapse (too few pictures, or see above)", row["id"])
            return
        day = (row["printed_on"] or "")[:10]
        name = uploads.clean_name(f"{row['name'][:100]} {day}".strip() + ".mp4", "mp4")
        db = connect(self.db_path)
        try:
            with db:
                uploads.add_row(db, row["id"], videos.RECORDING, stored, name, os.path.getsize(path))
        except Exception as e:   # the print was deleted while we were busy
            videos.unlink(path)
            log.info("print %s: its timelapse was not kept (%s)", row["id"], e)
            return
        finally:
            db.close()
        log.info("print %s: Bambu Monitor timelapse of %d pictures made in %.0f s", row["id"], used, time.monotonic() - started)


def progress(state, print_id):
    """What a Session needs to know, from the printer's status."""
    stage = bambu_status.as_int(state.get("stg_cur"))
    return {"print_id": print_id, "state": state.get("gcode_state"),
            "stage": None if stage in bambu_status.IDLE_STAGES else stage,
            "layer": bambu_status.as_int(state.get("layer_num")), "total": bambu_status.as_int(state.get("total_layer_num")),
            "remaining_s": (bambu_status.as_int(state.get("mc_remaining_time")) or 0) * 60,
            "liveview_off": bambu_status.liveview_off(state) is True}
