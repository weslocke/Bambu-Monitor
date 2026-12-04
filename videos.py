"""Videos of a print: which kinds there are, and making them playable in a browser with a preview image.

Two kinds of video can belong to a print (files.kind):
- 'timelapse': recorded by the printer and fetched from its storage (timelapse.py), or uploaded by hand;
- 'recording': made by Bambu Monitor itself from the camera (recorder.py).
"""
import logging
import os
import sqlite3
import shutil
import subprocess

import thumbs
import uploads
from db import connect

TIMELAPSE, RECORDING = uploads.TIMELAPSE, uploads.RECORDING
KINDS = (TIMELAPSE, RECORDING)
KINDS_SQL = f"('{TIMELAPSE}', '{RECORDING}')"
PART = ".part"           # a file that is still being written

log = logging.getLogger("bambu_monitor.videos")


def unlink(path):
    try:
        os.remove(path)
    except OSError:
        pass


def run_ffmpeg(args, dst, timeout, fmt):
    """ffmpeg <args> → dst, which only appears once it is complete. True when it worked."""
    if shutil.which("ffmpeg") is None:
        return False
    part = dst + PART
    try:
        res = subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *args, "-f", fmt, part],
                             stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
        if res.returncode == 0 and os.path.getsize(part) > 0:
            os.replace(part, dst)
            return True
        reason = (res.stderr or b"").decode("utf-8", "replace").strip()[-300:]
    except (OSError, subprocess.TimeoutExpired) as e:
        reason = e
    log.warning("making %s failed: %s", os.path.basename(dst), reason)
    unlink(part)
    return False


H264 = ["-an", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart"]


def to_mp4(src, dst, timeout=1800):
    """Re-encodes a video (the AVI of older models, for example) to H.264 MP4, which browsers play."""
    return run_ffmpeg(["-protocol_whitelist", "file", "-i", src, *H264], dst, timeout, "mp4")


def make_poster(upload_dir, stored_name):
    """The last moment of a video as an image: the finished print."""
    os.makedirs(os.path.join(upload_dir, thumbs.SUBDIR), exist_ok=True)
    return run_ffmpeg(["-protocol_whitelist", "file", "-sseof", "-1", "-i", os.path.join(upload_dir, stored_name),
                       "-frames:v", "1", "-update", "1", "-c:v", "mjpeg", "-q:v", "4", "-vf", "scale='min(1280,iw)':-2"],
                      thumbs.poster_path(upload_dir, stored_name), 60, "image2")


FAILED_DAYS = "timelapse_failed_days"    # setting: delete videos of failed prints after this many days; 0 = keep
FAILED_CHOICES = (0, 1, 7, 30)


def failed_days(settings):
    value = settings.get(FAILED_DAYS) or "0"
    return int(value) if value.isdigit() and int(value) in FAILED_CHOICES else 0


def drop_failed(db_path, upload_dir):
    """Deletes the videos of failed prints that are older than the setting allows. Off by default."""
    db = connect(db_path)
    try:
        days = failed_days(dict(db.execute("SELECT key, value FROM settings WHERE key = ?", (FAILED_DAYS,)).fetchall()))
        if not days:
            return 0
        with db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                f"SELECT f.id, f.stored_name FROM files f JOIN prints p ON p.id = f.print_id WHERE f.kind IN {KINDS_SQL} "
                "AND p.status = 'failed' AND datetime(f.created_at) <= datetime('now', ?)", (f"-{days} days",)).fetchall()
            db.executemany("DELETE FROM files WHERE id = ?", [(r["id"],) for r in rows])
    finally:
        db.close()
    for r in rows:
        unlink(os.path.join(upload_dir, r["stored_name"]))
        thumbs.remove(upload_dir, r["stored_name"])
    if rows:
        log.info("deleted %d videos of failed prints older than %d days", len(rows), days)
    return len(rows)


class Upkeep:
    """Converts stored videos that a browser cannot play and makes missing previews. Every video is tried
    once per start, so one that ffmpeg cannot read does not keep it busy."""

    def __init__(self, db_path, upload_dir, convert=to_mp4, poster=make_poster):
        self.db_path, self.upload_dir = db_path, upload_dir
        self.convert, self.poster = convert, poster
        self.tried = set()

    def run(self):
        try:
            drop_failed(self.db_path, self.upload_dir)
        except sqlite3.Error as e:   # busy: next time
            log.warning("deleting videos of failed prints: %s", e)
        db = connect(self.db_path)
        try:
            rows = db.execute(f"SELECT id, stored_name FROM files WHERE kind IN {KINDS_SQL} ORDER BY id").fetchall()
        finally:
            db.close()
        for r in rows:
            stored = r["stored_name"]
            if not os.path.isfile(os.path.join(self.upload_dir, stored)):
                continue
            if uploads.ext_of(stored) != "mp4" and stored not in self.tried:
                self.tried.add(stored)
                stored = self._to_mp4(r["id"], stored) or stored
            poster = thumbs.poster_path(self.upload_dir, stored)
            if not os.path.exists(poster) and (stored, "poster") not in self.tried:
                self.tried.add((stored, "poster"))
                self.poster(self.upload_dir, stored)

    def _to_mp4(self, file_id, stored):
        """Returns the new name; None when it failed (the original stays) or the video is gone."""
        src, new = os.path.join(self.upload_dir, stored), uploads.new_name("mp4")
        dst = os.path.join(self.upload_dir, new)
        if not self.convert(src, dst):
            return None
        db = connect(self.db_path)
        try:
            with db:
                done = db.execute(
                    "UPDATE files SET stored_name = ?, size = ?, "
                    "original_name = substr(original_name, 1, length(original_name) - ?) || 'mp4' "
                    "WHERE id = ? AND stored_name = ?",
                    (new, os.path.getsize(dst), len(uploads.ext_of(stored)), file_id, stored)).rowcount
        finally:
            db.close()
        unlink(src if done else dst)   # no row any more: the video was deleted in the meantime
        return new if done else None
