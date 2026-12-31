# Hardware notes

Host-side setup for the USB printer, and checks you can run by hand.

## Find the printer's device

The kernel `usblp` driver creates `/dev/usb/lp0`, `/dev/usb/lp1`, ... for each USB printer. Keep `usblp` loaded; do not blacklist it.

```sh
ls -l /dev/usb/
lsusb
```

Map the `/dev/usb/lpN` file into the container. Do not map `/dev/bus/usb/...` paths: their numbers change when the printer is replugged, and they give the container raw USB access it does not need.

```yaml
services:
  printmqttify:
    devices:
      - "/dev/usb/lp0:/dev/usb/lp0"
```

`PRINTER_DEVICE` must name the same path inside the container.

## More than one USB printer

The `lpN` numbers follow USB enumeration order and can swap between reboots. To see which printer is which, read each device's serial number:

```sh
cat /sys/class/usbmisc/lp0/device/../serial
cat /sys/class/usbmisc/lp1/device/../serial
```

To get a stable name, add a udev rule that creates a symlink for each printer. Take the vendor and product ids from `lsusb` (`ID <vendor>:<product>`) and the serial from the command above. Create `/etc/udev/rules.d/99-receipt-printers.rules`:

```
SUBSYSTEM=="usbmisc", KERNEL=="lp*", ATTRS{idVendor}=="<vendor>", ATTRS{idProduct}=="<product>", ATTRS{serial}=="<serial>", SYMLINK+="printer_one", GROUP="lp", MODE="0660"
```

Reload and replug the printer:

```sh
sudo udevadm control --reload-rules
sudo udevadm trigger
ls -l /dev/printer_one
```

Then map the symlink to a fixed path in the container:

```yaml
    devices:
      - "/dev/printer_one:/dev/usb/lp0"
```

and keep `PRINTER_DEVICE=/dev/usb/lp0`.

## Device permissions

The app runs as an unprivileged user and uses the device's group. Make the device group-writable on the host (mode `660`, for example group `lp`). If the device is not writable, the app runs as root and logs a warning.

## How a receipt is printed

Each message is rendered to a PDF, rasterised by Ghostscript at 203 dpi (384 dots wide on 48/58 mm paper, 576 dots on 80 mm), converted to ESC/POS raster commands, and written straight to `PRINTER_DEVICE`. No print server or printer driver is needed.

The settings that shape the output:

| Setting | Effect |
|---|---|
| `FEED_DIST` | Number of extra feeds (about 3 mm each) at the end of each page. |
| `EXTRA_FEED_MM` | Extra feed in millimetres before the cut. |
| `CUTTING` | `0` no cut, `1` cut after each page, `2` cut at the end of the job. |
| `BLANK_SPACE` | `1` skips trailing blank space, `0` feeds it. |
| `CASH_DRAWER1`, `CASH_DRAWER2` | `1` open the drawer before printing, `2` after. |
| `RASTER_HEIGHT_PX` | Maximum receipt length in dot lines (default 1600, about 200 mm). Each receipt is only as long as its content, up to this limit. |

## Capture output without a printer

To check the output without hardware, point the container at a regular file under `/tmp`:

```sh
touch /tmp/out.bin && chmod 666 /tmp/out.bin
```

In `docker-compose.override.yml`, mount that file at the `PRINTER_DEVICE` path instead of mapping the device:

```yaml
    volumes:
      - /tmp/out.bin:/dev/usb/lp0
```

Print one job, then inspect `/tmp/out.bin`. A USB printer device is write-only, so `cat /dev/usb/lpN` cannot capture output.

## Paper sensor

Every 60 seconds the app sends `DLE EOT 4` (`10 04 04`) to the printer and publishes the result to `<prefix>/paper` and `<prefix>/paper_low`. This needs a bidirectional printer. If the printer never answers, the log says `No paper status ... (printer may be unidirectional)` once and the paper topics are not published. While a job is printing the device is busy, and the last value stays.

To check by hand (with the container running):

```sh
docker compose exec printmqttify python3 - <<'PY'
import os, select
fd = os.open("/dev/usb/lp0", os.O_RDWR | os.O_NONBLOCK)
os.write(fd, b"\x10\x04\x04")
print(os.read(fd, 8) if select.select([fd], [], [], 1.0)[0] else "no response")
PY
```

Use your own `PRINTER_DEVICE` path. A one-byte answer is the status:

- bits 5 and 6 set (`& 0x60 == 0x60`): out of paper
- bits 2 and 3 set (`& 0x0C == 0x0C`): near-end sensor tripped (only on printers that have one)

Home Assistant entities for these topics are created by discovery; see [Home Assistant](../README.md#home-assistant).
