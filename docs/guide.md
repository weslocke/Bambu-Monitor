# Using Bambu Monitor

## The pages

**Prints** (the home page) has a card per printer at the top, running ones first, and all prints below with search and filters. **New print** adds one by hand, from a MakerWorld link or from a sliced file.

**A print's page** has its photos, details, 3D view, timelapses, temperature chart and files.
- **Edit** changes the details, such as the reason why a print failed.
- **Print again** opens the model file in Bambu Studio, or the model on MakerWorld. Nothing is sent to the printer. Bambu Studio downloads the file from Bambu Monitor, so use an address that works from that computer.
- A print of a model you printed before takes over its details (link, designer, tags, weight and so on).

**Printers** is for adding and editing printers, the live camera and **Check connection**.

**Timelapses** lists all videos with their size. Select failed prints, older repeats, or the printer's copy where there are two, and delete them together. The prints are kept.

**Statistics** shows hours, filament and success rate per month, printer and material, and why prints failed.

**Maintenance** has tasks per printer, due after a number of print hours or days, whichever comes first. A button adds a set of default tasks; adjust the intervals to your printer.

**Settings** is for notifications, timelapses, model files and backups.

## Notifications

Messages can go to ntfy, to Pushover, or to both. Set them up under **Settings**, choose what you want to hear about, save, and use **Send test notification**.

- **[ntfy](https://ntfy.sh):** install the app, think of a long topic name that nobody can guess, and subscribe to it. Fill in the same topic in Bambu Monitor. On the public ntfy.sh server anyone who knows the topic can read along.
- **[Pushover](https://pushover.net):** [make an application](https://pushover.net/apps/build) there, with [this icon](../static/pushover-icon.png) if you like, and fill in its API token and your user key. Messages about prints come with a picture from the camera, which you can switch off. During your quiet hours they make no sound, unless you allow that for failed and paused prints.

**A spool runs low** gives one message per spool, at the percentage you set. The printer only knows how much is left on spools with Bambu's chip. An external spool is shown as it was set on the printer, which cannot tell whether it is really there.

With **Address of Bambu Monitor** filled in, a message links to the print's page. Use an address that works on your phone.

## When something does not work

| Problem | What to do |
|---|---|
| *421 Host … is not allowed* | Add the name to `ALLOWED_HOSTS` in `.env` and run `docker compose up -d` |
| It cannot be opened from another device | Set `BAMBU_MONITOR_BIND=0.0.0.0` in `.env` and run `docker compose up -d` |
| The printer does not appear on the home page | **Printers → Check connection**. Usually the IP address changed, or the access code was renewed. |
| No camera | Turn on **LAN Only Liveview** on the printer; some forget it after a restart |
| No timelapse from the printer | Was timelapse on for that print? The print's page says how the last look went; **Look on the printer now** tries again. |
| A timelapse is on the wrong print | Use **Move**, and check that `BAMBU_MONITOR_TZ` is the printer's time zone |
| No notifications | **Send test notification** under **Settings** shows what is wrong. Is the kind of message ticked under *When?* |
| The link in a message does not open | Fill in an **Address of Bambu Monitor** that works on your phone. Away from home you need a VPN. |
| No 3D model on a P2S | Turn on **Device → Print Options → Store Sent Files on External Storage** in Bambu Studio, with a USB stick in the printer |
| A print has the status *Unknown* | The listener was off when it ended. Set the status with **Edit**. |

The logs often tell more:

```bash
docker compose logs --tail 100 bambu-monitor        # the web app
docker compose logs --tail 100 bambu-monitor-mqtt   # the listener: printers, timelapses, model files
```
