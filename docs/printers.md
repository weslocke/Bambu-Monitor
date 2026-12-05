# Printers

## Connecting a printer

Under **Printers → Add printer**, choose the model and fill in the IP address, serial number and access code. All three are on the printer, under *Settings → Network/WLAN*. Tick **Live connection on**. The listener picks it up within a minute. **Check connection** on the Printers page tests the status, camera and storage.

Give the printer a fixed address in your router, so it can still be found after a restart. LAN-only mode and developer mode are not needed.

### What is sent to the printer

Bambu Monitor reads the printer's status, camera and files. It cannot start, stop or change a print. It changes only two things on the printer, and only when you ask:

- On a printer with two cameras (a P3C with a BirdsEye camera), the camera button next to **Live video** chooses which one the printer shows. It sends the same command as Bambu Studio, and the printer has one live view, so Bambu Studio, Bambu Handy and Bambu Monitor's own timelapse see the change too.
- It can delete a timelapse after saving it, which is off by default.

| Connection | Port | For |
|---|---|---|
| MQTT | 8883 | Status; the camera switch is the only message sent |
| RTSPS | 322 | Camera of X1, H2 and P2 series and the P3C |
| TLS | 6000 | Camera of A1 and P1 series; internal storage of the newer models |
| FTPS | 990 | USB stick or SD card |

### How prints are recorded

- A print appears when the printer starts it and is closed when it finishes or fails, with the error code.
- Empty fields are filled in from the printer. What you filled in yourself is kept.
- If the listener restarts during a print, it continues with the same print. If it missed the end, the print gets the status *Unknown*.
- A print that you delete while it is running stays deleted.

## Camera

Turn on **LAN Only Liveview** in the printer's network settings (the name differs a little per model and firmware). Some printers forget it after a restart; the home page then says so, and a notification can be sent.

All viewers share one connection to the printer, which closes 15 seconds after the last one leaves.

## Timelapses

### Made by Bambu Monitor

On by default for each printer (**Printers → Edit**). The listener takes a picture from the camera at every layer and makes a video when the print ends. This needs LAN Only Liveview.

- A video is 15 seconds up to 450 layers, and longer above that (900 layers is 30 seconds).
- The toolhead stays visible. From several pictures per layer, the ones are picked in which it moves least.
- Pauses are left out, and a restart of the listener continues the same recording.

### From the printer

When timelapse is switched on for a print, the printer stores a video of its own. The listener fetches it after the print and adds it to the print's page. The method comes from [bambu-timelapse-sync](https://github.com/pmaxhogan/bambu-timelapse-sync) ([credits](../CREDITS.md)).

- **Where it looks:** the USB stick or SD card and, on newer models, the internal storage.
- **When:** one minute after the print ends, then after 3, 10 and 30 minutes, then every hour, until the video is there or the print is older than `TIMELAPSE_LOOKBACK_HOURS`. **Look on the printer now** on the print's page asks right away.
- **Which print:** videos are matched by print number or name, or otherwise by the time in the file name. Set `BAMBU_MONITOR_TZ` to the printer's time zone. A video on the wrong print can be moved with **Move**.
- **Deleting here:** a video that you delete is not downloaded again.
- **Deleting on the printer:** only with *Delete a timelapse from the printer once it is stored here* (**Settings**), and only after the size of the copy has been checked. Videos of prints that Bambu Monitor does not know are never downloaded or deleted.
- Videos that browsers cannot play, such as the AVI files of some models, are converted to MP4.

## Model files

The sliced file (`.gcode.3mf`) is added to a print soon after it starts. The P3C hands it out by itself. The P2S does not, but it can keep a copy on its USB stick: in Bambu Studio, turn on **Device → Print Options → Store Sent Files on External Storage**.

You can switch this off under **Settings**, and add a file by hand on the print's page.

## 3D view

A print with a sliced file from Bambu Studio or Orca Slicer can be seen layer by layer. During a print the model is shown next to the camera: what is printed is solid, the rest is see-through, and the bar on the right shows the height. It follows the layer number from the printer, so it shows what *should* be on the plate, not what is.

Your browser does the drawing (WebGL 2). On a phone it only loads after a tap on **3D model**.

## Supported models

| Model | Camera | Tested |
|---|---|---|
| P2S | RTSPS | **yes** |
| P3C | RTSPS | **yes** |
| X1, X1C, X1E | RTSPS | no, expected to work |
| H2D, H2D Pro, H2C, H2S | RTSPS | no, expected to work |
| P1P, P1S | JPEG, about one image every 1–2 seconds | no, expected to work |
| A1, A1 mini | JPEG, about one image every 1–2 seconds | no, expected to work |
| Other | choose by hand | no |

*Expected to work* means: built after the report formats documented in [ha-bambulab](https://github.com/greghesp/ha-bambulab) and tested with reports in those formats, but never with such a printer. What a model does not report, such as the chamber temperature of an A1, is left out.
