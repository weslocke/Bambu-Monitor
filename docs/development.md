# Development

Bambu Monitor is a Flask app and a listener that share one SQLite database. There is no build step and no JavaScript framework.

```bash
python3 -m venv venv && . venv/bin/activate
pip install -r requirements.txt
python app.py                     # http://127.0.0.1:8100
python mqtt_listener.py           # second terminal; live status at http://127.0.0.1:8101/live
python -m unittest discover -s tests
```

## Dependencies

`requirements.in` lists the direct ones; `requirements.txt` is generated from it with every package pinned and hashed, so a build gets exactly the same Python packages. To update: change `requirements.in` (or add `--upgrade` for the indirect ones) and run, with the Python version of the Dockerfile,

```bash
pip install pip-tools
pip-compile --generate-hashes --strip-extras --no-emit-index-url requirements.in
```

## Tests

The tests always use a fresh temporary data folder, whatever `DATA_DIR` is set to, and refuse to delete anything elsewhere (`tests/testenv.py`; import it before `app` in a new test).

The thumbnail tests need ffmpeg and the JavaScript test needs Node.js; without them they are skipped (with `REQUIRE_FFMPEG=1` and `REQUIRE_NODE=1` they fail instead, as in CI). Everything in the image, with ffmpeg and without network:

```bash
docker run --rm --network none -u "$(id -u):$(id -g)" -e PYTHONDONTWRITEBYTECODE=1 -e DATA_DIR=/tmp/bmtest \
  -v "$PWD":/src:ro -w /src --entrypoint python bambu-monitor:local -m unittest discover -s tests
```

GitHub Actions (`.github/workflows/tests.yml`) and Forgejo Actions (`.forgejo/workflows/tests.yml`) run the tests on every push and pull request, with the same steps in a `python:3.12-slim` container with ffmpeg.

## How it is organised

- Files: `app.py` (routes and pages), `db.py` (schema and database helpers), `uploads.py` and `thumbs.py` (files and thumbnails), `makerworld.py` and `slicer.py` (import), `security.py` (host and cross-site checks, headers), `mqtt_listener.py` (the listener), `timelapse.py` (timelapse download), `recorder.py` (Bambu Monitor's own timelapse), `internal.py` (the printer's internal storage), `videos.py` (conversion and previews), `repeats.py` (repeat prints), `stats.py`, `housekeeping.py` (backups and clean-up), `bambu_*.py` (report fields, models, error codes), `camera.py`, `maintenance.py`, `notify.py` (ntfy and Pushover).
- Internal values are lowercase snake_case, shown through `LABELS` in `app.py` (status: `planned`, `printing`, `succeeded`, `failed`, `unknown`, `reprint`; fail reason: `adhesion`, `warping`, `spaghetti`, `clog`, `power_loss`, `other`; speed profile: `silent`, `standard`, `sport`, `ludicrous`; printer models in `bambu_models.py`).
- Front end: plain HTML, CSS and JavaScript in `templates/` and `static/`; the 3D view is `gcode.js` (reads the file) and `layers.js` (draws it); own inline SVG icons in `icons.py`; Inter and JetBrains Mono self-hosted in `static/fonts/`.
- Accessibility: a status is always an icon plus a word, never colour alone; visible focus; text contrast at least 4.5:1, form field borders at least 3:1; the chart colours are checked for colour blindness and have direct labels and a table.
- The raw report fields are translated in `bambu_status.py`; missing fields must simply drop out.
- Colour names: `bambu_colors_data.json` is generated from Bambu Studio's list with `python3 scripts/update_bambu_colors.py`.
- Error texts: `bambu_errors_data.json` is generated from ha-bambulab with `python3 scripts/update_bambu_errors.py` (optionally `--ref <sha>`); own texts and suggested fail reasons are in `bambu_errors.py`.
