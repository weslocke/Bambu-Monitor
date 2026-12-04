# Bambu Monitor

A self-hosted monitor and print log for Bambu Lab printers. It follows your printers live over the local network, keeps a page for every print (photos, video, model file, settings, filament) and saves the timelapses. Your printers stay in normal cloud mode.

> [!IMPORTANT]
> **Bambu Monitor stands on two open-source projects:**
>
> - **[Printvault](https://github.com/emphyri0/printvault)** by **Emphyrio** (MIT). Bambu Monitor *is* Printvault, developed further: the print log, the live connection, the camera, the import, maintenance, notifications and the design all come from it.
> - **[bambu-timelapse-sync](https://github.com/pmaxhogan/bambu-timelapse-sync)** by **pmaxhogan** (MIT). The way timelapses are fetched from the printer, checked and only then removed comes from it.
>
> What came from where, and everything else that was used, is in **[CREDITS.md](CREDITS.md)**.

> [!WARNING]
> **There is no login.** Anyone who can reach Bambu Monitor can see, change and delete everything, and watch the printer's camera. Only run it on a network you trust (your home network, or a VPN such as WireGuard or Tailscale), never directly on the internet.

![Home page: live video of the running print, its 3D model, progress and temperatures](docs/screenshots/home.webp)

![The print log, with a photo of every print](docs/screenshots/prints.webp)

## What it does

**While printing**
- One card per printer: camera, progress, finish time, temperatures, fans, speed, AMS humidity, and the filament in every AMS slot with its colour and how much is left.
- A 3D model next to the camera that grows along with the print, layer by layer.
- Notifications on your phone through [Pushover](https://pushover.net) (with a camera picture) or [ntfy](https://ntfy.sh): finished, failed, paused, serious warnings, maintenance due, a spool running low.

**For every print**
- A page is made automatically when a print starts, and closed when it ends, with a photo from the camera.
- Two timelapses: the printer's own, and one that Bambu Monitor makes from the camera with a picture at every layer.
- The sliced model file, the filament used, a temperature chart, and error codes in plain words with a link to the Bambu wiki.
- Import of details from a MakerWorld link or a sliced 3MF. A repeat print takes over the details of the previous one.

**Over time**
- Search and filters, statistics per month, printer and material, and maintenance tasks by print hours or days.
- A page with all videos, to clear out those of failed and repeated prints.

| 3D view | Statistics | Phone |
|---|---|---|
| ![A two-colour dragon in the 3D view](docs/screenshots/3d-view.webp) | ![Statistics per month, printer and material](docs/screenshots/statistics.webp) | ![The running print on a phone](docs/screenshots/phone.webp) |

## Quick start

You need a computer that is always on, with Docker and its compose plugin.

```bash
git clone https://github.com/weslocke/Bambu-Monitor.git
cd Bambu-Monitor
cp .env.example .env        # then set SECRET_KEY in it (the file says how)
mkdir -p data
docker compose up -d --build
```

Bambu Monitor now runs at `http://127.0.0.1:8100` on that computer. To open it from other devices too, set these in `.env` and run `docker compose up -d` again:

| Variable | Set it to |
|---|---|
| `BAMBU_MONITOR_BIND` | `0.0.0.0` to open it to your whole network |
| `BAMBU_MONITOR_TZ` | Your printer's time zone, such as `America/New_York` |
| `ALLOWED_HOSTS` | The name you open it by, such as `nas.lan`. Not needed for an IP address. |

Then add your printer under **Printers → Add printer**: IP address, serial number and access code (on the printer under *Settings → Network/WLAN*), and tick **Live connection on**. For the camera, turn on **LAN Only Liveview** in the printer's network settings.

## Documentation

| | |
|---|---|
| **[Installation](docs/installation.md)** | All settings, updating, backups, reverse proxy, moving over from Printvault |
| **[Printers](docs/printers.md)** | Connecting a printer, camera, timelapses, model files, supported models |
| **[Using Bambu Monitor](docs/guide.md)** | The pages one by one, and what to do when something does not work |
| **[Development](docs/development.md)** | Running it without Docker, tests, how the code is organised |
| **[Credits](CREDITS.md)** | The projects this is built on |
| **[Changelog](CHANGELOG.md)** | What changed |

## Printers

Tested on a **P2S** and a **P3C**. The X1, H2, P1 and A1 series are expected to work but have not been tried ([details](docs/printers.md#supported-models)). Without a Bambu Lab printer you can still use the print log by hand.

Bambu Monitor cannot start, stop or change a print: it only listens to the printer's status. The one thing it can change on a printer is to delete a timelapse after saving it, and only if you turn that on.

## Licence

MIT, as Printvault and bambu-timelapse-sync are. Their copyright notices are in [LICENSE](LICENSE) and [THIRD-PARTY-NOTICES.txt](THIRD-PARTY-NOTICES.txt) and must stay with the code.

Bambu Lab, Bambu Studio, Bambu Handy and MakerWorld are trademarks of their owners. Bambu Monitor is an independent project, not affiliated with or endorsed by Bambu Lab, nor by the authors of the projects it is built on.
