# Changelog

## Unreleased

Bambu Monitor is a modified version of [Printvault](https://github.com/emphyri0/printvault) by Emphyrio. These are the changes since Printvault 1.0.0.

- **New name:** Bambu Monitor, with new documentation and [credits](CREDITS.md). The settings `PRINTVAULT_BIND` and `PRINTVAULT_TZ` are now `BAMBU_MONITOR_BIND` and `BAMBU_MONITOR_TZ`, and the containers have new names ([moving over](docs/installation.md#moving-over-from-printvault)).
- **Timelapses:** when a print ends, the listener downloads its timelapse from the printer's storage (FTPS, port 990) and attaches it to the print, where it plays in the browser. The video can be deleted on its own, or goes with the print when the print is deleted; a deleted video is not fetched again. Optionally the file is removed from the printer once it is stored. Built after [bambu-timelapse-sync](https://github.com/pmaxhogan/bambu-timelapse-sync). Tested on a P2S and a P3C.
- **Internal storage:** timelapses that the printer keeps on its internal storage are found too (port 6000, as Bambu Studio does), and the sliced model file is attached to the print (on a P2S by way of its USB stick). Tested on a P2S and a P3C.
- **3D view** of sliced files, layer by layer, and live next to the camera during a print.
- **Bambu Monitor's own timelapse** of every print, made from the camera with a picture at every layer.
- **Timelapses page** with sizes, quick selections (failed prints, older repeats) and bulk delete. Videos can be uploaded by hand and moved to another print, and have a preview image. Optional: delete videos of failed prints after a number of days.
- **Pushover** for notifications, next to ntfy, with a picture from the camera. Messages can link to the print's page.
- **Filament:** the printer's card shows what is in every AMS slot and on the external spool, with its colour and how much is left; point at a slot for the colour's name and order code. Each print keeps the filament and colour name of every slot and the external spool at the time, shown on its page and when pointing at its colours in the list. Optional: a notification when a spool runs low, at a percentage you choose.
- **Two cameras:** on a printer with a BirdsEye camera, a button next to **Live video** switches between the cameras.
- **Notifications** when a print pauses, the printer gives a serious warning, or LAN Only Liveview is off.
- **Printers:** connection check, a camera page, and the P3C as a model.
- **Repeat prints** take over details from earlier prints of the same model; **statistics** page; database backup and clean-up of leftover files.
- **Fixed:** many cases in which a print was merged with another, never closed, or got the wrong video; frozen live video (also when a P2S stops sending to one connection as another closes); files left behind after deleting or failed uploads.

## Printvault v1.0.0 – 2026-11-25

First release, by Emphyrio: a self-hosted archive for 3D prints, with a live, read-only connection to Bambu Lab printers. Only the P2S has been tested on hardware; other models are expected to work.

- **Prints:** photos, model files, material, filament colours, weight, print time, slicer settings, tags and notes, with search and filters.
- **Import** from a MakerWorld link or a sliced 3MF/G-code file.
- **Live connection** (MQTT, read-only): prints are created and closed automatically; the home page shows the running print with progress, temperatures, fans, filament and AMS humidity.
- **Camera:** live image, refreshed image on the running print's card, and an automatic photo when a print finishes or fails.
- **Temperature and stage chart** per print.
- **Error codes** as readable text with a wiki link and a suggested fail reason.
- **Maintenance** tasks per printer, by print hours and/or days.
- **Notifications** via ntfy: print finished, print failed, maintenance due.
- **Print again** in Bambu Studio or through MakerWorld.
- **Thumbnails:** scaled-down WebP versions of photos, without metadata; originals are kept unchanged.
- **Security:** host name and cross-site request checks. There is no login: only run it on a trusted network.
- **Interface:** dark, image-first and usable on a phone, without requests to other sites.
