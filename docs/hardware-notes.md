# Hardware notes

Things that live outside this repo but that the container depends on.

## Two thermal printers on one host

`lsusb` shows two:

- `09c5:0588` — serial `588U0324375`. Enumerates and accepts data, but does
  not mark paper. Its firmware self-test prints, so the head works; the data
  path does not.
- `0416:5011` — STMicroelectronics POS58, serial `Printer`. **This is the one
  that prints.** It is what `PRINTER_DEVICE` should point at (`/dev/usb/lp0`
  or `/dev/usb/lp1`, whichever the checks below report for it).

The kernel assigns `/dev/usb/lp0` and `/dev/usb/lp1` in enumeration order, and
the two printers **swap between them** across reboots and `modprobe` cycles.
Check which is which before assuming:

```sh
cat /sys/class/usbmisc/lp0/device/../serial
cat /sys/class/usbmisc/lp1/device/../serial
```

The working printer is the one whose serial is *not* `588U0324375`.

## Why the kernel device instead of usb://

Historically the print queue reached the printer through CUPS. CUPS'
libusb USB backend enumerates the device and then loops on
`+connecting-to-device` / `-connecting-to-device` forever — it can see the
printer but cannot claim the interface from inside the container. Jobs sit at
"Waiting for printer to become available" and eventually trip `MaxJobTime`.

Writing to the kernel character device works, so the handler writes there
directly (`/dev/usb/lp1` by default). The image contains no CUPS and no
printer driver; there is no queue configuration to match this path.

`usblp` must stay loaded. Do not blacklist it.

## docker-compose

Credentials belong in `.env` (git-ignored), not in the compose file. The service
needs the printer's character device, not raw USB access and not privilege:

```yaml
    devices:
      - "/dev/usb/lp1:/dev/usb/lp1"
```

Mounting `/dev/bus/usb` would hand the container every USB device on the host
and is not needed: the kernel's `usblp` node is what the handler writes.
A pinned `devices:` entry like `/dev/bus/usb/001/004` is what caused a
ten-day silent outage when the device renumbered to `001/006`.

## From PPD filter to direct device writes (2026-10)

CUPS deprecated and then removed PPD-based drivers (CUPS 3.x has no
`lpadmin -P`, no `*cupsFilter`). The klirichek/zj-58 driver this fork
shipped is exactly that kind of filter: a C binary (`rastertozj`) that read
CUPS raster and PPD options, plus PPDs generated in 2016.

The pipeline now runs entirely in the app, with no spooler in between:

    reportlab PDF -> ghostscript pbmraw (1bpp, 203dpi, 384px wide)
                  -> app/escpos.py (port of rastertozj's emission logic)
                  -> direct write to /dev/usb/lpN (PRINTER_DEVICE)

What was ported, byte-for-byte, from rastertozj.c:

- `GS v 0 0` raster bands, max 24 rows each, width capped at 384 px
  (48 bytes) on 48/58 mm paper and 576 px (72 bytes) on 80 mm paper.
- Blank bands are skipped with `ESC J 24` — printed out only when
  `BLANK_SPACE=0`, the old `BlankSpace=0Print` choice.
- Page end: `ESC J 0x18` repeated `FEED_DIST` times (PPD default was
  `2feed9mm` -> 2), then `ESC i` cut when `CUTTING=1`
  (`CutAtTheEndOfPage`); `CUTTING=2` cuts at job end.
- Cash drawers: `ESC p 0/1 0x40 0x50` before print (`*_DRAWER*=1`) or
  after (`=2`), wrapped around `ESC @` init/reset in the same order the C
  filter used.
- gs `pbmraw` rows are packed 1 bpp, black=1 — identical bit polarity to
  CUPS raster and to ESC/POS `GS v 0`, so bands transfer without
  repacking.

The old PPD options are environment variables on the container:
`FEED_DIST`, `BLANK_SPACE`, `CUTTING`, `CASH_DRAWER1`, `CASH_DRAWER2`
(numeric choice indexes, same meaning as before; code defaults 2/1/1/0/0).
The tracked compose sets `FEED_DIST=0` and `CUTTING=0`, mirroring this
host's former CUPS queue options (`FeedDist=0feed3mm`, `Cutting=0NoCutting`)
so receipts match the old production prints.

### Why lp/the raw queue is NOT in the data path (2026-10, learned the
### hard way by byte-testing both stacks)

CUPS' `cups-files.conf(5)` says it outright: "File devices cannot be used
with 'raw' print queues - a PPD file is required." Verified experimentally
in containers: a `-m raw` queue with `file:/dev/usb/lpN` spools the bytes,
marks the job `job-completed-successfully`, and writes **zero bytes** to
the device - cupsd routes `application/vnd.cups-raw` through a `-` MIME
sink and never starts the file backend. The old bookworm/PPD stack printed
only because the PPD selected the `rastertozj` filter chain; with the PPD
gone there is nothing to write. Even a PPD + `-o raw` (empty filter set)
writes nothing. This is on CUPS 2.4.2 and 2.4.10 alike, and is why the
original raw-queue work was reverted.

So the handler writes the ESC/POS bytestring straight to
`PRINTER_DEVICE` (default derived from `PAPER_DEVICE`) with `O_SYNC`:
bytes either reach the printer or the log says exactly why not. Because no
part of the data path needed a spooler, the image no longer ships CUPS at
all: availability opens `PRINTER_DEVICE` for writing and closes it again
(EBUSY counts as online, since a job or the paper poll holds the node).
There is no queue and therefore nothing that could disagree with the device.

Regression gate: `scripts/smoke_test.sh` regenerates the ESC/POS stream
with real ghostscript in CI. To capture a known-good receipt without a
reader, start the container with `PRINTER_DEVICE=/tmp/out.bin`, print one
job, and byte-diff `/tmp/out.bin` against the stream the same pipeline emits
in-process (`generate_pdf()` then `pdf_to_escpos()`, as the smoke test does).
A USB printer node is write-only, so `cat /dev/usb/lp1` cannot capture it.

## Page length (was a PPD matter)

The old PPD page sizes (`X48MMY60MM` etc.) became ghostscript geometry:
`RASTER_WIDTH_PX` (384 for 48 mm and "58 mm" paper, 576 for 80 mm; set by
`PAPER_WIDTH_MM`) x a per-receipt raster height at 203 dpi. The
historical lesson still applies: rastertozj padded every job to the full
declared page length, so with a 210 mm declared page a two-line receipt fed
eight inches of paper. The reportlab stage sizes each receipt's PDF to its
own content and the raster is sized from that page, so short receipts stay
short; `RASTER_HEIGHT_PX` is a hard cap now — a page is never built taller
than it, so extra message lines are dropped from the bottom (never the title
or first lines) and the handler logs a loud warning, not silence.

## Paper sensor

The handler polls the printer with `DLE EOT 4` (`10 04 04`) on the same
60s cadence as the availability check, and publishes `ON`/`OFF` to
`printer/paper` and `printer/paper_low` (both retained). On
`printer/paper`, `ON` means paper is present. On `printer/paper_low`,
`ON` means the near-end sensor has tripped.

Not every unit has a near-end sensor. If yours does not, those bits stay
clear and `printer/paper_low` simply reports `OFF` forever.

This needs a **bidirectional** printer. If yours only has a bulk-out
endpoint the query is never answered, the handler logs
"No paper status ... (printer may be unidirectional)" once, and the topic
is simply never published — it does not report a false "out".

Check by hand before assuming it works:

```sh
sudo docker compose exec printmqttify python3 - <<'PY'
import os, select
fd = os.open("/dev/usb/lp1", os.O_RDWR | os.O_NONBLOCK)
os.write(fd, b"\x10\x04\x04")
print(os.read(fd, 8) if select.select([fd], [], [], 1.0)[0] else "no response")
PY
```

A one-byte response is the status. Bits 5 and 6 both set (`& 0x60 == 0x60`)
means out of paper; bits 2 and 3 both set (`& 0x0C == 0x0C`) means the
near-end sensor has tripped, on units that have one.

The query opens the device directly, so it returns EBUSY while a print job
is being written. That is treated as "unknown" and the last retained value stands.

### Home Assistant

Discovery creates the paper sensors, availability and the counters
automatically, so no YAML is needed. See
[Home Assistant](../README.md#home-assistant) for the entity list and the
topic values.
