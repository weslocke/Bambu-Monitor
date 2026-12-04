"""Disk space of the stored files, files that belong to nothing any more, and copies of the database."""
import os
import sqlite3
import time
from contextlib import closing

import thumbs
from db import DATA_DIR, DB_PATH, UPLOAD_DIR

BACKUP_DIR = os.path.join(DATA_DIR, "backups")
KEEP_BACKUPS = 10
FRESH_SECONDS = 3600      # a newer file may belong to an upload or download that is still running


def usage(db):
    """{kind: (number, bytes)} of the stored files."""
    return {r[0]: (r[1], r[2]) for r in
            db.execute("SELECT kind, COUNT(*), COALESCE(SUM(size), 0) FROM files GROUP BY kind ORDER BY 3 DESC")}


def leftovers(db):
    """[(path, bytes)] of the files in the uploads folder that no print or printer uses."""
    names = [n for folder in (UPLOAD_DIR, os.path.join(UPLOAD_DIR, thumbs.SUBDIR)) if os.path.isdir(folder)
             for n in os.scandir(folder) if n.is_file(follow_symlinks=False)]
    # after the listing, so that a file stored in the meantime is known
    used = {r[0] for r in db.execute("SELECT stored_name FROM files UNION SELECT photo FROM printers WHERE photo IS NOT NULL")}
    out, limit = [], time.time() - FRESH_SECONDS
    for entry in names:
        in_thumbs = os.path.basename(os.path.dirname(entry.path)) == thumbs.SUBDIR
        owner = entry.name.rsplit("-", 1)[0] if in_thumbs else entry.name
        try:
            info = entry.stat()
        except FileNotFoundError:
            continue
        if owner not in used and info.st_mtime < limit:
            out.append((entry.path, info.st_size))
    return out


def remove_leftovers(db):
    """Returns (number, bytes) of what was removed."""
    found = leftovers(db)
    for path, _size in found:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
    return len(found), sum(size for _path, size in found)


def backups():
    """[(name, bytes)] of the copies of the database, newest first."""
    try:
        names = [n for n in os.listdir(BACKUP_DIR) if n.startswith(("bambu-monitor-", "printvault-")) and n.endswith(".db")]
    except FileNotFoundError:
        return []
    names.sort(key=lambda n: n[-18:], reverse=True)   # by date and time; "printvault-" is from before the new name
    return [(n, os.path.getsize(os.path.join(BACKUP_DIR, n))) for n in names]


def backup():
    """Makes a consistent copy of the database, also while it is in use, and keeps the last KEEP_BACKUPS. It stays
    on the server: it holds the access codes of the printers, which no page ever shows."""
    os.makedirs(BACKUP_DIR, mode=0o700, exist_ok=True)
    name = time.strftime("bambu-monitor-%Y%m%d-%H%M%S.db")
    path = os.path.join(BACKUP_DIR, name)
    part = path + ".part"
    os.close(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600))
    with closing(sqlite3.connect(DB_PATH, timeout=30)) as src, closing(sqlite3.connect(part)) as dst:
        src.backup(dst)
    os.replace(part, path)
    for old, _size in backups()[KEEP_BACKUPS:]:
        os.remove(os.path.join(BACKUP_DIR, old))
    return name
