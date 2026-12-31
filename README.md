# PrintMQTTify (ZJ-58 / ZJ-80 / POS58 / MJ-5890G edition)

PrintMQTTify prints MQTT messages on a USB thermal receipt printer. It runs in Docker. Send it a JSON message from Home Assistant, Node-RED or any MQTT client, and a receipt comes out.

It also publishes the printer's paper state, availability and failed jobs to MQTT, creates the matching Home Assistant entities through MQTT discovery, and has a small web control panel on port 8080 with a status check, test buttons and a settings form.

## Supported hardware

- Any ESC/POS USB printer that Linux exposes as `/dev/usb/lpN` (the kernel `usblp` driver).
- Tested printers: Zijiang ZJ-58 / POS58 and MJ-5890G.
- Paper widths: 48 mm (default), 58 mm and 80 mm. 48 mm and 58 mm are tested on real printers; 80 mm is not.
- Image architectures: `linux/amd64`, `linux/arm64`, `linux/arm/v6`, `linux/arm/v7`.

Limits:

- About 40 lines of message text fit on one receipt by default (1600 dot lines, about 200 mm). Longer messages lose lines from the bottom. See [Long receipts](#long-receipts).
- The paper sensors need a printer that can answer back (bidirectional). On a send-only printer, printing works and the sensors stay empty.

---

## Requirements

- Docker with the Compose plugin.
- An MQTT broker, for example Mosquitto.
- A USB thermal printer plugged into the Docker host.

---

## Install

**1. Find the printer's device.**

```bash
ls /dev/usb/
```

It is usually `/dev/usb/lp0` or `/dev/usb/lp1`. If you have more than one USB printer, see [`docs/hardware-notes.md`](./docs/hardware-notes.md) to tell them apart.

**2. Get the files.**

```bash
git clone https://github.com/rainyvalley/ReceiptMQTT.git
cd ReceiptMQTT
```

**3. Create `.env`** next to `docker-compose.yml`. `MQTT_PASSWORD` and `ADMIN_PASS` are required; Compose will not start without them. Put comments on their own lines.

```bash
# Address of your MQTT broker
MQTT_BROKER=<mqtt-broker>
MQTT_USERNAME=<broker-username>
MQTT_PASSWORD=<broker-password>
# Password for the web panel (user name defaults to admin)
ADMIN_PASS=<panel-password>
# Your printer's device
PRINTER_DEVICE=/dev/usb/lp0
# Optional: publish the panel on this machine only
# WEB_PUBLISH_BIND=127.0.0.1
```

All other settings are listed in [Configuration](#configuration).

**4. Give the container the printer.** Create `docker-compose.override.yml` next to `docker-compose.yml`. Use the same path as `PRINTER_DEVICE`:

```yaml
services:
  printmqttify:
    devices:
      - "/dev/usb/lp0:/dev/usb/lp0"
```

Map the `/dev/usb/lpN` file. Do not map a `/dev/bus/usb/...` path.

**5. Start it.**

```bash
docker compose up -d
```

Compose pulls `ghcr.io/rainyvalley/receiptmqtt:latest` for your architecture.

**6. Print a test receipt.**

```bash
mosquitto_pub -h <mqtt-broker> -u <broker-username> -P <broker-password> \
  -t printer/commands \
  -m '{"printer_name": "ReceiptPrinter", "title": "Test", "message": "Hello, World!"}'
```

Or open `http://<host-ip>:8080`, log in with `admin` and your `ADMIN_PASS`, and press **Send Test Print**.

Nothing came out? Run `docker logs printmqttify_container` and see [Troubleshooting](#troubleshooting).

### Build the image yourself

```bash
docker build -f dockerfile -t ghcr.io/rainyvalley/receiptmqtt:local .
```

Then add `IMAGE_TAG=local` to `.env` and run `docker compose up -d`.

### Without Compose

```bash
docker run --name printmqttify_container -d \
  -p 127.0.0.1:8080:8080 \
  -v printmqttify_data:/app/data \
  --device=/dev/usb/lp0:/dev/usb/lp0 \
  --cap-drop ALL \
  --cap-add CHOWN --cap-add DAC_OVERRIDE --cap-add FOWNER \
  --cap-add SETUID --cap-add SETGID --cap-add KILL \
  --security-opt no-new-privileges:true \
  --restart unless-stopped \
  --env-file .env \
  ghcr.io/rainyvalley/receiptmqtt:latest
```

`docker run --env-file` does not strip comments at the end of a line, so keep comments on their own lines. With plain `docker run`, the defaults for `FEED_DIST` and `CUTTING` differ from Compose (see the table below).

---

## Configuration

Set these in `.env` and run `docker compose up -d` again. An unset or empty setting uses its default. A number that is invalid or too small is ignored, the default is used, and the log says so.

### Broker

| Setting | Default | What it does |
|---|---|---|
| `MQTT_BROKER` | placeholder with Compose, `localhost` with `docker run` | Broker address. Required in practice. |
| `MQTT_PORT` | `1883` | Broker port. Usually `8883` for TLS. |
| `MQTT_USERNAME` | placeholder with Compose, empty with `docker run` | Broker user name. |
| `MQTT_PASSWORD` | required with Compose | Broker password. |
| `MQTT_TLS` | off | `1` connects to the broker over TLS, using the system CA list. |
| `MQTT_TLS_CA` | system CAs | Path inside the container to a CA file, for a private CA. Mount it read-only. |
| `MQTT_TLS_INSECURE` | off | `1` skips the broker host name check. Testing only. |
| `MQTT_TOPIC_PREFIX` | `printer` | Builds every topic: `<prefix>/commands`, `/availability`, `/paper`, `/paper_low`, `/last_error`, `/dropped_total`, `/failed_total`. |
| `MQTT_TOPIC` | `<prefix>/commands` | Topic that print jobs arrive on. Overrides the prefix for this topic only. |
| `MQTT_AVAILABILITY_TOPIC` | `<prefix>/availability` | `online` / `offline` topic. |
| `MQTT_PAPER_TOPIC` | `<prefix>/paper` | Paper present topic. |
| `MQTT_PAPER_LOW_TOPIC` | `<prefix>/paper_low` | Paper near-end topic. |
| `MQTT_LAST_ERROR_TOPIC` | `<prefix>/last_error` | Last dropped or failed job. |
| `MQTT_DROPPED_TOTAL_TOPIC` | `<prefix>/dropped_total` | Count of dropped jobs. |
| `MQTT_FAILED_TOTAL_TOPIC` | `<prefix>/failed_total` | Count of failed jobs. |

Most installs only set `MQTT_TOPIC_PREFIX`. Leave the single-topic settings empty unless your broker needs a different layout.

### Printer and paper

| Setting | Default | What it does |
|---|---|---|
| `PRINTER_DEVICE` | `/dev/usb/lp1` | Printer device file inside the container. `PAPER_DEVICE` is accepted as an alias. |
| `PRINTER_NAME` | `ReceiptPrinter` | Name used in the panel's test message and as the default Home Assistant device name. |
| `BOOT_RECEIPT` | `1` | Print a short "online" receipt after the first broker connection. `0` turns it off. |
| `PAPER_WIDTH_MM` | `48` | Paper width: `48`, `58` or `80`. See [Paper width](#paper-width). |
| `FEED_DIST` | `0` with Compose, `2` with `docker run` | Extra paper feeds after each receipt, about 3 mm each. |
| `EXTRA_FEED_MM` | `0` | Extra paper to feed after each page, in millimetres, before the cut. |
| `CUTTING` | `0` with Compose, `1` with `docker run` | `0` no cut. `1` cut after each page. `2` cut at the end of the job. |
| `BLANK_SPACE` | `1` | `1` skips blank space at the end of a receipt. `0` feeds it. |
| `CASH_DRAWER1`, `CASH_DRAWER2` | `0` | `0` off. `1` open the drawer before printing. `2` open it after. |
| `RASTER_WIDTH_PX` | empty | Print area in dots. Leave empty; `PAPER_WIDTH_MM` sets it. |
| `RASTER_HEIGHT_PX` | `1600` | Longest receipt in dot lines (1600 is about 200 mm). See [Long receipts](#long-receipts). |
| `RASTER_DPI_X`, `RASTER_DPI_Y` | `203` | Print resolution. |

### Queue and limits

| Setting | Default | What it does |
|---|---|---|
| `PRINT_QUEUE_SIZE` | `16` | Jobs that may wait behind the one printing. When full, new messages are dropped. |
| `MAX_JOBS_PER_MINUTE` | `30` | Jobs accepted per minute, from all senders together. The rest are dropped. |
| `MAX_QUEUED_MESSAGES` | `256` | Outgoing MQTT messages the client buffers while the broker is unreachable. Not passed through by Compose: see the note below. |

Messages over 1 MiB are rejected. Also set `message_size_limit 1048576` on the broker; see [`docs/mqtt-broker-acls.md`](./docs/mqtt-broker-acls.md#bound-the-message-size).

### Web panel

| Setting | Default | What it does |
|---|---|---|
| `ADMIN_USER` | `admin` | Panel user name. |
| `ADMIN_PASS` | required | Panel password. The container will not start without it. |
| `WEB_BIND` | `0.0.0.0` | Address the panel listens on inside the container. Leave it alone with normal Docker networking. |
| `WEB_TLS_CERT`, `WEB_TLS_KEY` | empty | Paths inside the container to a certificate and key. Set both to serve HTTPS. See [Turn on HTTPS](#turn-on-https). |
| `LOGIN_MAX_FAILURES` | `5` | Wrong passwords in a row for one user name from one address before that pair is locked out. `0` turns the lockout off. |
| `LOGIN_LOCKOUT_SECONDS` | `60` | Length of the lockout. |
| `TEST_PRINT_COOLDOWN` | `10` | Seconds between test prints and test messages. `0` turns it off. |

### Home Assistant

| Setting | Default | What it does |
|---|---|---|
| `HA_DISCOVERY` | `1` | Publish discovery configs so Home Assistant creates the device and sensors. `0` turns it off. |
| `HA_DISCOVERY_PREFIX` | `homeassistant` | Discovery topic prefix. Change only if Home Assistant uses another one. |
| `HA_DEVICE_NAME` | `PRINTER_NAME` | Device name in Home Assistant. |
| `HA_NODE_ID` | derived from the command topic | Fixed id for the discovery topics, so broker ACLs stay the same if the topic changes. |

### Compose only

These are read by Compose and do not reach the app.

| Setting | Default | What it does |
|---|---|---|
| `IMAGE_TAG` | `latest` | Image tag to run: `latest`, `beta`, a version such as `1.2.3` or `1.2`, `sha-<commit>`, or `local` for your own build. |
| `WEB_PUBLISH_BIND` | `0.0.0.0` | Host address the panel port is published on. `127.0.0.1` means this machine only. |
| `MEM_LIMIT` | `512m` | Container memory limit. Use `384m` on a board with 512 MB of RAM or less. |

### Settings not passed through by Compose

`MAX_QUEUED_MESSAGES` and `SETTINGS_FILE` (default `/app/data/settings.json`, where the panel saves its values) are read by the app but are not listed in `docker-compose.yml`. Setting them in `.env` has no effect. To set them, add them to `docker-compose.override.yml`:

```yaml
services:
  printmqttify:
    environment:
      - MAX_QUEUED_MESSAGES=512
```

With `docker run`, pass them with `-e` or `--env-file`.

### Settings in the panel

These can also be changed in the web panel, without a restart:

- paper width, extra feed length, printer device
- MQTT broker, user name and password
- MQTT topic prefix

Rules:

- A value set in the environment always wins and shows as "set in the environment" (read-only) in the panel. Under Compose, `PAPER_WIDTH_MM`, `PRINTER_DEVICE`, `MQTT_BROKER`, `MQTT_USERNAME` and `MQTT_PASSWORD` are always set, so change those in `.env`.
- Paper width and device apply to the next print. Broker, login and topic changes reconnect within a few seconds; the log says `Settings changed: ...`.
- A device chosen in the panel must be an existing character device. If the app cannot write to it, restart the container.
- Values are saved in `/app/data/settings.json` (mode 600, includes the MQTT password) on the `printmqttify_data` volume. `docker compose down -v` deletes them.
- Changing the topic prefix also changes the Home Assistant discovery topics, unless `HA_NODE_ID` is set. Update your broker ACL to match.

### Paper width

Set `PAPER_WIDTH_MM` in `.env` and restart, or change it in the panel.

| Value | Print area | Dots | Typical printer |
|---|---|---|---|
| `48` (default) | 48 mm | 384 | ZJ-58 / POS58 |
| `58` | 48 mm | 384 | "58 mm" printers |
| `80` | 72 mm | 576 | ZJ-80 and other 80 mm printers |

Any other value falls back to `48`. If an 80 mm receipt comes out cut off or too narrow, set it back to `48` and open an issue.

### Long receipts

By default a receipt is at most 1600 dot lines (about 200 mm): the title, a divider and about 40 lines of text. Each receipt is only as long as its content, so a short message stays short. Extra lines are dropped from the bottom and the log says:

`Receipt is too long for RASTER_HEIGHT_PX=1600; dropping the last N message line(s) from the bottom`

To print longer receipts, raise `RASTER_HEIGHT_PX` (for example `3200` for about 400 mm) and run `docker compose up -d`. Lower it if long receipts should not use that much paper.

---

## Usage

### Message format

Publish JSON to the command topic (default `printer/commands`), with `retain` off:

```json
{"printer_name": "ReceiptPrinter", "title": "Shopping", "message": "Milk\nBread"}
```

- `printer_name` is required but does not choose a printer; every job goes to `PRINTER_DEVICE`.
- `title` prints in bold above a divider. It is one line; line breaks become spaces.
- `message` prints below, wrapped to the paper width. Line breaks are kept; runs of spaces and tabs become one space.
- Latin letters, accented Western letters, digits, curly quotes and dashes print. Emoji and non-Latin scripts print as placeholder marks.
- Messages over 65,536 characters are cut. Retained messages are ignored.

### How jobs are handled

- Jobs print one at a time, in arrival order.
- When `PRINT_QUEUE_SIZE` jobs are waiting, or more than `MAX_JOBS_PER_MINUTE` arrived in the last minute, the newest message is dropped, logged and published to `<prefix>/last_error`.
- On `docker stop`, the current job gets up to 10 seconds to finish. Waiting jobs are discarded.
- If the broker is down, the container keeps retrying and reconnects on its own.

### Web panel

Open `http://<host-ip>:8080` and log in with `ADMIN_USER` / `ADMIN_PASS`.

- **Send Test Print** prints a test pattern directly, without MQTT.
- **Send Test Message** publishes a print job through the broker, which tests the login, topic and network.
- `/status` returns JSON with `online`, `device` and, when known, `mqtt_online`.

To call `/test-print` or `/test-message` with curl, add `-H "X-Requested-With: PrintMQTTify"`.

### MQTT topics

| Topic | Payload |
|---|---|
| `<prefix>/commands` | Print jobs (in). |
| `<prefix>/availability` | `online` when the container runs, the device opens and the broker granted the command subscription; otherwise `offline`. Does not detect a printer that is switched off or jammed. |
| `<prefix>/paper` | `ON` paper present, `OFF` out of paper. |
| `<prefix>/paper_low` | `ON` near-end sensor tripped, `OFF` not. Printers without that sensor always report `OFF`. |
| `<prefix>/last_error` | JSON: `timestamp` (UTC), `kind` (`dropped` or `failed`), `message` (first 40 characters of the title plus a short error), `dropped_total`, `failed_total`. |
| `<prefix>/dropped_total` | Jobs dropped since the container started. |
| `<prefix>/failed_total` | Jobs that failed or were refused since the container started. |

All output topics are retained. The paper state is polled every 60 seconds; if the printer does not answer, the last value stays. A message that is not valid JSON, not a JSON object, or has no `printer_name` counts as `failed`.

---

## Home Assistant

### Discovery

With `HA_DISCOVERY=1` (the default), the printer appears as one MQTT device with these entities:

| Entity | Type | Topic |
|---|---|---|
| Paper | problem binary sensor | `<prefix>/paper` |
| Paper low | problem binary sensor | `<prefix>/paper_low` |
| Availability | connectivity binary sensor | `<prefix>/availability` |
| Last error | sensor (`dropped` or `failed`, JSON attributes) | `<prefix>/last_error` |
| Dropped jobs | sensor, total increasing | `<prefix>/dropped_total` |
| Failed jobs | sensor, total increasing | `<prefix>/failed_total` |

Entity ids come from the device name. With the default name they are `binary_sensor.receiptprinter_paper`, `binary_sensor.receiptprinter_paper_low` and so on. If you set `HA_DEVICE_NAME`, check the ids under **Settings > Devices & Services** and adjust the examples below.

With `HA_DISCOVERY=0`, create MQTT entities by hand from the topics above.

The startup log and the panel's settings page show the broker ACL line discovery needs, for example `topic write homeassistant/+/receiptmqtt_printer_commands/+/config`. See [`docs/mqtt-broker-acls.md`](./docs/mqtt-broker-acls.md).

### Print a message

```yaml
  - action: mqtt.publish
    metadata: {}
    data:
      evaluate_payload: false
      qos: "2"
      retain: false
      topic: printer/commands
      payload: >-
        {"printer_name": "ReceiptPrinter", "title": "{{
        now().strftime('%Y-%m-%d %H:%M:%S') }}", "message": "Example
        text"}
```

More examples, including printing a to-do list, are in [`docs/HA Script Examples.md`](./docs/HA%20Script%20Examples.md).

### Notify when the paper runs out

Paste into a new automation via **⋮ > Edit in YAML**. Replace `notify.mobile_app_your_phone` with your own notify action.

```yaml
alias: Receipt printer out of paper
description: ""
mode: single
triggers:
  - trigger: state
    entity_id: binary_sensor.receiptprinter_paper
    to: "on"
    for:
      hours: 0
      minutes: 1
      seconds: 0
conditions:
  - condition: template
    value_template: >-
      {{ (as_timestamp(now()) -
      as_timestamp(state_attr('automation.receipt_printer_out_of_paper','last_triggered'),
      0)) > 3600 }}
actions:
  - action: notify.mobile_app_your_phone
    metadata: {}
    data:
      message: Receipt printer is out of paper.
```

### Notify when paper is low, and print a reminder

```yaml
alias: Receipt printer paper low
description: ""
mode: single
triggers:
  - trigger: state
    entity_id: binary_sensor.receiptprinter_paper_low
    to: "on"
    for:
      hours: 0
      minutes: 1
      seconds: 0
conditions:
  - condition: state
    entity_id: binary_sensor.receiptprinter_paper
    state: "off"
  - condition: template
    value_template: >-
      {{ (as_timestamp(now()) -
      as_timestamp(state_attr('automation.receipt_printer_paper_low','last_triggered'),
      0)) > 21600 }}
actions:
  - action: notify.mobile_app_your_phone
    metadata: {}
    data:
      message: Receipt printer is low on paper.
  - action: mqtt.publish
    metadata: {}
    data:
      evaluate_payload: false
      qos: "2"
      retain: false
      topic: printer/commands
      payload: >-
        {"printer_name": "ReceiptPrinter", "title": "{{
        now().strftime('%Y-%m-%d %H:%M:%S') }}", "message": "Paper is low.
        Time to replace the roll."}
```

Notes:

- The `last_triggered` template names the automation's own entity id, which comes from its alias. If you rename the automation, update the template, or the cooldown stops working.
- Sensors are polled every 60 seconds, so a notification can take up to two minutes.

### Offline alert

```yaml
alias: Receipt printer offline
description: ""
mode: single
triggers:
  - trigger: state
    entity_id: binary_sensor.receiptprinter_paper
    to: unavailable
    for:
      hours: 0
      minutes: 30
      seconds: 0
actions:
  - action: notify.mobile_app_your_phone
    metadata: {}
    data:
      message: Receipt printer has been offline for 30 minutes.
```

The sensors go `unavailable` when the container is down or the printer device is gone. A printer that is plugged in but jammed or switched off is not detected.

---

## Two printers

Run one container per printer. Each needs its own topic prefix, so the printers do not read each other's jobs.

**One printer per host.** Clone the repo on each host and use the same `docker-compose.yml`. Only `.env` and the device mapping differ. Example `.env` for the first printer:

```bash
MQTT_BROKER=<mqtt-broker>
MQTT_USERNAME=printer_one
MQTT_PASSWORD=<broker-password-one>
MQTT_TOPIC_PREFIX=printer_one
PRINTER_DEVICE=/dev/usb/lp0
HA_DEVICE_NAME=Printer one
ADMIN_PASS=<panel-password-one>
```

Use `printer_two` and its own passwords for the second.

**Both printers on one host.** Put two services in one Compose file, give the second one host port `8081:8080`, its own device and its own settings. The `/dev/usb/lpN` numbers can swap after a reboot, so map each container from a udev symlink; see [`docs/hardware-notes.md`](./docs/hardware-notes.md).

**Broker logins.** Give each printer its own broker login, limited to its own topic tree. A ready-made Mosquitto ACL and the checks are in [`docs/mqtt-broker-acls.md`](./docs/mqtt-broker-acls.md).

**Memory.** Each container uses about 100-150 MB. Allow at least 1 GB of RAM for two printers on one host.

---

## Security

| What | Default | What to do |
|---|---|---|
| Who may print | Anyone who can publish to the command topic. | In the broker, allow only Home Assistant (or your sender) to publish to `<prefix>/commands`, and only this container to publish to the other `<prefix>/` topics. See [`docs/mqtt-broker-acls.md`](./docs/mqtt-broker-acls.md). |
| Broker traffic | Plain MQTT on port 1883. | Use a TLS listener: `MQTT_PORT=8883`, `MQTT_TLS=1`, and `MQTT_TLS_CA` for a private CA. |
| Web panel | Plain HTTP on every interface. | [Turn on HTTPS](#turn-on-https), or set `WEB_PUBLISH_BIND=127.0.0.1` and reach the panel through an SSH tunnel. Do not expose port 8080 to the internet. |
| Panel password | 5 wrong passwords lock that user name and address out for 60 seconds. | Use a long, unique `ADMIN_PASS`. |
| Flooding | 16 waiting jobs, 30 jobs per minute, 1 MiB per message. | Lower `PRINT_QUEUE_SIZE` or `MAX_JOBS_PER_MINUTE` for stricter limits, and set the broker's `message_size_limit`. |
| Container rights | Runs as an unprivileged user with most capabilities dropped. | Make the printer device group-writable on the host (for example mode `660`, group `lp`). Otherwise the app runs as root and logs a warning. |

### Turn on HTTPS

**1. Make a certificate.** In the folder with `docker-compose.yml` (add your host name or IP after `certs`):

```bash
scripts/make-cert.sh certs <host-name-or-ip>
```

This writes `certs/panel.crt` (mode 644) and `certs/panel.key` (mode 600, owned by uid 10001, the container's app user). If the script cannot change the owner, run `sudo chown 10001:10001 certs/panel.key`. To use your own certificate, skip this step and give the key the same owner and mode.

**2. Mount the folder.** In `docker-compose.override.yml`, under the service:

```yaml
    volumes:
      - ./certs:/certs:ro
```

**3. Set the paths in `.env`:**

```bash
WEB_TLS_CERT=/certs/panel.crt
WEB_TLS_KEY=/certs/panel.key
```

**4. Restart** with `docker compose up -d` and open `https://<host-ip>:8080`. The browser warns about a self-signed certificate; accept it once or import `panel.crt`. With curl, add `--cacert certs/panel.crt`.

If the log says `Using plain HTTP`, one of the two settings is missing, or the files cannot be read: check the mount path and that the key is owned by uid 10001.

---

## Updating

Prebuilt image:

```bash
cd ReceiptMQTT
git pull
docker compose pull
docker compose up -d
```

Self-built image:

```bash
git pull
docker build -f dockerfile -t ghcr.io/rainyvalley/receiptmqtt:local .
docker compose up -d
```

Panel settings are kept on the `printmqttify_data` volume. Do not use `docker compose down -v` unless you want to delete them.

---

## Troubleshooting

Run `docker logs printmqttify_container`. More checks are in [`docs/troubleshooting.md`](./docs/troubleshooting.md).

| Log line | Meaning | What to do |
|---|---|---|
| `Wrote N ESC/POS bytes to /dev/usb/lpN.` | The job reached the printer. | If no paper moved, check the cable, power and paper. |
| `Error printing job: ...` | The job failed, usually a wrong device path. | Make `PRINTER_DEVICE` match the `devices:` mapping. |
| `Device busy (attempt 1/8); retrying shortly` | The device was in use for a moment. | Nothing; it retries for about 2 seconds. |
| `Receipt is too long for RASTER_HEIGHT_PX=...` | Bottom lines were dropped. | See [Long receipts](#long-receipts). |
| `WARNING: print queue full ...` | Jobs arrive faster than they print. | Send fewer, or raise `PRINT_QUEUE_SIZE`. |
| `WARNING: more than 30 jobs in a minute ...` | Rate limit reached. | Find the sender, or raise `MAX_JOBS_PER_MINUTE`. |
| `Error decoding JSON` or `Missing 'printer_name'` | The message was refused. | Fix the payload; see [Message format](#message-format). |
| `Cannot reach MQTT broker ...` | Wrong address or port, or the broker is down. | Check `MQTT_BROKER` and `MQTT_PORT`. |
| `Failed to connect, return code 4` (or `5`) | The broker refused the login. | Check `MQTT_USERNAME` and `MQTT_PASSWORD`. |
| `ERROR: the broker refused the subscription to ...` | The broker ACL blocks the command topic. | Fix the ACL; the app retries every 30 seconds. See [`docs/mqtt-broker-acls.md`](./docs/mqtt-broker-acls.md). |
| `No paper status from ... (printer may be unidirectional)` | The printer does not answer paper queries. | Printing still works; the paper sensors stay empty. |
| `Printer device check failed for ...` | The device could not be opened. | Check the device path and permissions. |
| `WARNING: ... is not writable by the unprivileged 'receipt' user` | The app is running as root. | Make the device group-writable on the host (mode `660`). |
| `WARNING: connecting to the MQTT broker without a username and password` | No broker login is set. | Set `MQTT_USERNAME` and `MQTT_PASSWORD`. |

---

## Credits

- [Aesgarth/PrintMQTTify](https://github.com/Aesgarth/PrintMQTTify): the original MQTT print client (CC0-1.0).
- [klirichek/zj-58](https://github.com/klirichek/zj-58): the ZJ-58/ZJ-80 driver; [`app/escpos.py`](./app/escpos.py) is a Python port of its ESC/POS output logic.

---

## License

This project is licensed under the BSD 2-Clause License; see [`LICENSE`](./LICENSE). Upstream PrintMQTTify code is CC0-1.0. The ESC/POS port in [`app/escpos.py`](./app/escpos.py) remains BSD-2-Clause, © Aleksey N. Vinogradov (klirichek), under the terms in [`LICENSE.zj-58`](./LICENSE.zj-58).

---

## A note on AI assistance

Parts of this fork — code, configuration, and documentation — were written with the help of generative AI. Everything in here was reviewed, tested against real hardware, and corrected by a human before being committed; nothing was accepted on the model's say-so. Hardware debugging notes are in [`docs/hardware-notes.md`](./docs/hardware-notes.md).
