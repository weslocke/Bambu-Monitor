# Credits

Bambu Monitor exists because other people published their work under open licences. Two projects matter most.

## Printvault, by Emphyrio

**<https://github.com/emphyri0/printvault>** · MIT License · Copyright (c) 2026 Emphyrio

Bambu Monitor is a modified version of Printvault. It started as a copy of [commit 232a5c3](https://github.com/emphyri0/printvault/commit/232a5c377fb20adddec30ee1846863888e092099) (25 November 2026, just after version 1.0.0), and most of what you see and use is Emphyrio's work:

- the print log itself: prints with photos, files, filament, settings, tags and notes, with search and filters;
- the read-only live connection over MQTT, which makes and closes prints by itself and works with the printer in cloud mode;
- the camera, for both kinds of Bambu Lab printers, and the photo at the end of a print;
- the import from MakerWorld and from sliced files, and *Print again* in Bambu Studio;
- the temperature chart, the error codes in plain words, the maintenance tasks and the ntfy notifications;
- the protection against other websites, and the thumbnails without metadata;
- the design of the interface, the icons, the Docker setup and the test suite.

Added or changed since then: timelapse downloads, timelapses made from the camera, the 3D view, model files from the printer, the Timelapses and Statistics pages, repeat prints, Pushover notifications, the camera page and connection check, support for the P3C, backups and clean-up, a new layout of the home page, and many fixes. The [changelog](CHANGELOG.md) lists them. Mistakes in those parts are not Emphyrio's.

## bambu-timelapse-sync, by pmaxhogan

**<https://github.com/pmaxhogan/bambu-timelapse-sync>** · MIT License · Copyright (c) 2026 pmaxhogan

This project copies timelapses from the printer to your own storage and then frees the space on the printer. Bambu Monitor does the same in [`timelapse.py`](timelapse.py), written anew in Python after the method of its `sync.sh`:

- reading the printer's storage over its own file service (implicit FTPS on port 990, with TLS session reuse);
- recognising a video that is still being written by its changing size, because the printer's file times cannot be trusted;
- deleting a video from the printer only after the size of the copy has been checked;
- taking the preview images along, so nothing is left behind on the card;
- using few connections, because the printer allows only a handful.

If saving timelapses is all you need, use bambu-timelapse-sync itself: it is a small container that does exactly that, and it can also find the printer on the network by itself.

## Also used

| Project | Licence | What for |
|---|---|---|
| [ha-bambulab](https://github.com/greghesp/ha-bambulab), by greghesp and contributors | MIT, Copyright (c) 2023 ha-bambulab contributors | Error code texts and stage names (which come from Bambu Lab), what each printer model supports, and the camera protocol on port 6000. Mostly already part of Printvault. |
| [open-bamboo-networking](https://github.com/ClusterM/open-bamboo-networking), by ClusterM | AGPL | Its notes on how the printer's internal storage can be read. `internal.py` is a separate implementation; no code was copied. |
| [Bambu Studio](https://github.com/bambulab/BambuStudio), by Bambu Lab | AGPL | Its source shows what some fields in the printer's reports mean, how to open a file in it and how to switch cameras. The names and order codes of Bambu's filament colours come from its colour list. No code was copied. |
| [Inter](https://rsms.me/inter/) and [JetBrains Mono](https://www.jetbrains.com/lp/mono/) | SIL Open Font License 1.1 | The fonts, in `static/fonts/` |

Bambu Monitor runs on [Flask](https://flask.palletsprojects.com/), [gunicorn](https://gunicorn.org/), [Eclipse Paho](https://eclipse.dev/paho/) and [FFmpeg](https://ffmpeg.org/).

The full licence texts and notices are in [LICENSE](LICENSE), [THIRD-PARTY-NOTICES.txt](THIRD-PARTY-NOTICES.txt) and `static/fonts/`. None of these projects endorses Bambu Monitor.
