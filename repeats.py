"""Prints of the same model: details filled in once are taken over by the next print of it."""
import os
import shutil

import uploads
from db import insert, update

# About the model: the same for every print with this name.
MODEL_FIELDS = ("description", "source_url", "designer", "license", "tags")
# About the sliced file: only for a print of the same plate that took about as long.
SLICE_FIELDS = ("layer_height", "infill", "nozzle_temp", "bed_temp", "filament_g")
# The printer does not report which spools a print used, so these are only taken over when asked for.
ASKED_FIELDS = ("material", "color")
SAME_TIME = 0.1
AUTO_PHOTO_SQL = "(original_name LIKE 'thumbnail-plate-%' OR original_name LIKE 'makerworld-cover.%')"


def others(db, p, columns="o.*"):
    """Other prints with the same name, newest first."""
    return db.execute(f"SELECT {columns} FROM prints o WHERE o.name = ? AND o.id != ? "
                      "ORDER BY COALESCE(o.started_at, o.printed_on, o.created_at) DESC, o.id DESC",
                      (p["name"], p["id"])).fetchall()


def _same_slice(a, b):
    ta, tb = a["print_time_min"], b["print_time_min"]
    return bool(ta and tb and a["plate"] == b["plate"] and a["status"] == b["status"] == "succeeded"
                and abs(ta - tb) <= max(2, SAME_TIME * max(ta, tb)))


def fields(p, o, asked=False):
    """Columns that print p may take over from print o."""
    return MODEL_FIELDS + (SLICE_FIELDS if _same_slice(p, o) else ()) + (ASKED_FIELDS if asked else ())


def carry_over(db, print_id, sources=None):
    """Fills the empty details of a print from other prints of the same model. Returns the filled columns."""
    p = db.execute("SELECT * FROM prints WHERE id = ?", (print_id,)).fetchone()
    data = {}
    for o in others(db, p) if sources is None else sources:
        for col in fields(p, o, asked=sources is not None):
            if p[col] in (None, "") and col not in data and o[col] not in (None, ""):
                data[col] = o[col]
    if data:
        update(db, "prints", print_id, data)
    return list(data)


def copy_files(db, print_id, source_id):
    """Copies the model files (and the images that came with them) of another print that are not here yet.
    Returns the stored names of the copies; the caller commits, or removes them when that fails."""
    have = {tuple(r) for r in db.execute("SELECT original_name, size FROM files WHERE print_id = ?", (print_id,))}
    copied = []
    try:
        for f in db.execute(f"SELECT * FROM files WHERE print_id = ? AND (kind = 'model' OR (kind = 'photo' AND {AUTO_PHOTO_SQL})) "
                            "ORDER BY id", (source_id,)).fetchall():
            src = os.path.join(uploads.UPLOAD_DIR, f["stored_name"])
            if (f["original_name"], f["size"]) in have or not os.path.isfile(src):
                continue
            stored = uploads.new_name(uploads.ext_of(f["stored_name"]))
            copied.append(stored)
            shutil.copyfile(src, os.path.join(uploads.UPLOAD_DIR, stored))
            insert(db, "files", {"print_id": print_id, "kind": f["kind"], "stored_name": stored,
                                 "original_name": f["original_name"], "size": f["size"]})
    except BaseException:
        for stored in copied:
            uploads.remove(stored)
        raise
    return copied
