"""Numbers for the statistics page."""
MONTHS = 12
# only prints that really ran
RAN = "p.status IN ('succeeded', 'failed', 'unknown')"
SUMS = """COUNT(*) AS n, SUM(p.status = 'succeeded') AS ok, SUM(p.status = 'failed') AS bad,
          COALESCE(SUM(p.print_time_min), 0) AS minutes, COALESCE(SUM(p.filament_g), 0) AS grams"""
# only what was filled in: the AMS reports every spool that is loaded, not which ones a print used
MATERIAL = "COALESCE(p.material, '')"


def _rows(db, select, joins="", order="n DESC"):
    return [dict(r, rate=rate(r)) for r in db.execute(
        f"SELECT {select}, {SUMS} FROM prints p {joins} WHERE {RAN} GROUP BY 1 ORDER BY {order}")]


def rate(r):
    """Success rate in %, of the prints whose outcome is known."""
    known = (r["ok"] or 0) + (r["bad"] or 0)
    return round(100 * (r["ok"] or 0) / known) if known else None


def _previous(month):
    year, m = map(int, month.split("-"))
    return f"{year - 1}-12" if m == 1 else f"{year}-{m - 1:02d}"


def months(db, today):
    """The last MONTHS months, newest first and without gaps, back to the first print."""
    found = {r["month"]: r for r in _rows(db, "substr(COALESCE(p.printed_on, p.created_at), 1, 7) AS month")
             if r["month"] and len(r["month"]) == 7}
    out, month, first = [], today.strftime("%Y-%m"), min(found, default=None)
    while first and month >= first and len(out) < MONTHS:
        out.append(found.get(month) or {"month": month, "n": 0, "ok": 0, "bad": 0, "minutes": 0, "grams": 0, "rate": None})
        month = _previous(month)
    return out


def load(db, today):
    total = db.execute(f"SELECT {SUMS} FROM prints p WHERE {RAN}").fetchone()
    return {
        "total": dict(total, rate=rate(total)),
        "months": months(db, today),
        "printers": _rows(db, "pr.id AS id, pr.name AS name", "LEFT JOIN printers pr ON pr.id = p.printer_id"),
        "materials": _rows(db, f"{MATERIAL} AS name"),
        "fails": db.execute("SELECT COALESCE(NULLIF(fail_reason, ''), '') AS name, COUNT(*) AS n FROM prints "
                            "WHERE status = 'failed' GROUP BY 1 ORDER BY n DESC").fetchall(),
    }
