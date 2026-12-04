# Installation

You need a computer that is always on, with Docker and its compose plugin. The [quick start](../README.md#quick-start) has the commands. Two containers start: `bambu-monitor` (the web app) and `bambu-monitor-mqtt` (the listener, which follows the printers).

By default only the computer itself can open Bambu Monitor. **There is no login**, so think before you change that: everyone who can reach it can see, change and delete everything.

- **For your whole network:** set `BAMBU_MONITOR_BIND=0.0.0.0` and open `http://<ip-address>:8100`.
- **By name** (`nas.lan`): add the name to `ALLOWED_HOSTS`. Other names are refused with *421 Host … is not allowed*. `localhost` and IP addresses always work.

## Settings in `.env`

Run `docker compose up -d` after a change.

| Variable | Default | Meaning |
|---|---|---|
| `SECRET_KEY` | *(required)* | Long random text for the session cookie |
| `BAMBU_MONITOR_BIND` | `127.0.0.1` | Address that port 8100 is opened on; `0.0.0.0` is the whole network |
| `ALLOWED_HOSTS` | *(empty)* | Extra host names, separated by commas |
| `BAMBU_MONITOR_TZ` | `Europe/Brussels` | Time zone; use the printer's, so timelapses find their print |
| `MAX_UPLOAD_MB` | `200` | Largest upload |
| `CAMERA_FPS`, `CAMERA_WIDTH` | `5`, `1280` | Live image of X1, H2 and P2 series printers and the P3C |
| `TIMELAPSE_DIR` | `timelapse` | Folder with the timelapses on the printer's storage |
| `TIMELAPSE_LOOKBACK_HOURS` | `48` | How long after a print its timelapse is looked for |
| `TRUSTED_PROXIES` | `0` | Number of reverse proxies in front of the app ([see below](#behind-a-reverse-proxy)) |
| `UID`, `GID` | `1000` | User and group the containers run as; must be able to write to `./data` |

Rarely needed: `TIMELAPSE_SETTLE_SECONDS` (`15`, the pause before checking whether a video is still growing) and `MQTT_RELOAD_SECONDS` (`60`, how often the listener reads the printer settings again).

Notifications, timelapse downloads and model files are set in the app, under **Settings**.

## Updating

```bash
git pull
docker compose up -d --build
```

Your settings and data are kept, and the database is updated by itself. A print that is running continues to be followed after the restart.

## Data and backups

Everything is in `./data`. Back up that folder and you have everything.

| In `data/` | Contents |
|---|---|
| `bambu-monitor.db` | The database, including the printers' access codes |
| `uploads/` | Photos, model files and videos; `uploads/thumbs/` can be deleted and is made again |
| `backups/` | Copies of the database, made under **Settings → Storage and backup** (the last 10 are kept) |
| `frames/` | Pictures for timelapses in the making, up to about 1 GB during a print with many layers |

To go back to a copy of the database:

```bash
docker compose down
cp data/backups/<copy>.db data/bambu-monitor.db
docker compose up -d
```

## Moving over from Printvault

Bambu Monitor reads Printvault's data as it is. Make a backup of Printvault's `data/` folder first: Printvault itself is not guaranteed to work with the data afterwards.

1. In Printvault's folder: `docker compose down`.
2. Copy its `data/` folder and `.env` to the folder of Bambu Monitor.
3. In `.env`, rename `PRINTVAULT_BIND` to `BAMBU_MONITOR_BIND` and `PRINTVAULT_TZ` to `BAMBU_MONITOR_TZ`.
4. In Bambu Monitor's folder: `docker compose up -d --build`.

The database keeps its old name, `printvault.db`. Use that name when you put back a copy.

## Behind a reverse proxy

When a proxy on the same computer handles HTTPS, set `TRUSTED_PROXIES=1` (the number of proxies) and put the name people type in the browser in `ALLOWED_HOSTS`. Links, such as the one for Bambu Studio, are then right.

Caddy and Traefik send the needed headers by themselves. For nginx, add:

```nginx
proxy_set_header X-Forwarded-Proto $scheme;
proxy_set_header X-Forwarded-Host $host;
```

Only set `TRUSTED_PROXIES` when the app can be reached through the proxy alone. Otherwise anyone can send false headers and have links point to another host.

## Security

The network is the boundary. Within it, Bambu Monitor protects you against other websites in your browser:

- Only known host names are answered (against DNS rebinding).
- Requests that change something must come from Bambu Monitor's own pages. Scripts that send no browser headers, such as curl, still work.
- Access codes, the ntfy token and the Pushover keys are never shown. A new printer address needs its access code again, and a new ntfy server its token, so neither can be sent elsewhere unnoticed.
- Photos are recognised by their content, not their name, and shown without metadata such as GPS positions. The originals are stored unchanged.
- The pages load nothing from other sites. The server itself only contacts your printers, ntfy or Pushover if you set them up, and MakerWorld when you import from it.
