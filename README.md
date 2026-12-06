# PrintMQTTify (ZJ-58 / ZJ-80 / POS58 / MJ-5890G edition)

PrintMQTTify prints MQTT messages on a USB thermal receipt printer. It runs in Docker. Send it a message from Home Assistant, Node-RED or any MQTT client, and a receipt comes out.

It works with Zijiang **ZJ-58**, the widely sold **POS58**, the **MJ-5890G**, and clones that speak ESC/POS. It prints on **48 mm** wide paper by default. For other paper widths, see [Paper width](#paper-width). A typical use is a Home Assistant shopping list, reminder or alert.

**Tested printers:** Zijiang ZJ-58 / POS58, and the MJ-5890G. **Tested paper widths:** 48 mm and 58 mm.

It is built to work with any USB printer that Linux exposes as a `/dev/usb/lpN` device (`lp0`, `lp1`, ...; the kernel `usblp` driver creates these). The receipt width and height are adjustable, so you can fit the roll and the length of receipt your printer takes: see [Paper width](#paper-width) and [Long receipts](#long-receipts).

## What you get

- A listener on one MQTT topic (default `printer/commands`). Each JSON message prints one receipt.
- Paper and paper-low state, and printer availability, published to MQTT for Home Assistant.
- A list of dropped and failed jobs, published to MQTT.
- A small web control panel on port 8080 (always on) with a status check, a **Send Test Print** button, a **Send Test Message** button and a settings form.
- Home Assistant MQTT discovery: the printer and its sensors appear on their own.

What it does not do yet:

- **Proof that 80 mm works.** 80 mm paper is supported by one setting, but only 48 mm and 58 mm have been tested on real printers.
- **Long receipts.** About **10 lines** of message text fit on one receipt. A longer message is dropped from the bottom, line by line, and a warning is logged; the title and first lines always print. See [Long receipts](#long-receipts).
- **Printers that only receive.** The paper sensors need a printer that can answer back. If yours cannot, printing still works and the sensors stay empty.

---

## Install

You need Docker and an MQTT broker (for example Mosquitto). The image is published for 64-bit x86 (`linux/amd64`), 64-bit ARM (`linux/arm64`), 32-bit ARMv6 (`linux/arm/v6`) and 32-bit ARMv7 (`linux/arm/v7`), all from one Alpine base image. Find your printer's device with `lsusb` and `dmesg | grep usb`. It is usually `/dev/usb/lp0` or `/dev/usb/lp1`. If you have two USB printers, the numbers can swap after a reboot. See [`docs/hardware-notes.md`](./docs/hardware-notes.md).

**1. Get the files.**

```bash
git clone https://github.com/rainyvalley/ReceiptMQTT.git
cd ReceiptMQTT
```

**2. Pick an image.**

- **Prebuilt (recommended).** `docker-compose.yml` already points at `ghcr.io/rainyvalley/receiptmqtt:latest`. Compose pulls the right architecture for your host on the first start. Other tags: `beta` (test builds) and `sha-<commit>`.
- **Build it yourself.** Run `docker build -f dockerfile -t ghcr.io/rainyvalley/receiptmqtt:local .` in the repo, then put `IMAGE_TAG=local` in your `.env` so Compose uses that local image. The build works on every supported architecture; on a 32-bit single-board computer it takes a while.

**3. Create `.env`** next to `docker-compose.yml`. **`MQTT_PASSWORD` and `ADMIN_PASS` are required.** Compose will not start without them.

```bash
MQTT_BROKER=192.0.2.10          # your broker's address
MQTT_USERNAME=your-username
MQTT_PASSWORD=your-password
ADMIN_PASS=your-panel-password  # password for the web panel
PRINTER_DEVICE=/dev/usb/lp0     # your printer (default /dev/usb/lp1)
# WEB_PUBLISH_BIND=127.0.0.1    # recommended: panel on this machine only
```

Every other setting is in [Settings](#settings).

On a board with 512 MB of RAM or less, give the container a lower ceiling than the default 512 MB, so the host's OOM killer does not have to choose between the container and the rest of the system:

```bash
MEM_LIMIT=384m                   # in .env
```

**4. Give the container the printer.** Create `docker-compose.override.yml` next to `docker-compose.yml`. The path must be the same as `PRINTER_DEVICE`.

```yaml
services:
  printmqttify:
    devices:
      - "/dev/usb/lp0:/dev/usb/lp0"
```

Map the `/dev/usb/lpN` file, never a `/dev/bus/usb/...` path. Those numbers change when you replug the printer.

**5. Start it.**

```bash
docker compose up -d
```

**6. Print something.**

```bash
mosquitto_pub -h <broker> -u <user> -P <pass> -t printer/commands \
  -m '{"printer_name": "ReceiptPrinter", "title": "Test", "message": "Hello, World!"}'
```

Nothing came out? Run `docker logs printmqttify_container` and read [If something looks wrong](#if-something-looks-wrong).

You can also open `http://<host>:8080`, log in with `ADMIN_USER` (default `admin`) and `ADMIN_PASS`, and press **Send Test Print**. That prints a test pattern without MQTT.

### Without Compose

```bash
docker run --name printmqttify_container -d \
  -p 127.0.0.1:8080:8080 \
  --device=/dev/usb/lp0:/dev/usb/lp0 \
  --cap-drop ALL \
  --cap-add CHOWN --cap-add DAC_OVERRIDE --cap-add FOWNER \
  --cap-add SETUID --cap-add SETGID --cap-add KILL --cap-add NET_BIND_SERVICE \
  --security-opt no-new-privileges:true \
  --env-file .env \
  ghcr.io/rainyvalley/receiptmqtt:latest
```

Put the settings in `.env` as above, not on the command line. Plain `docker run` uses the program's own defaults for feeding and cutting (see `FEED_DIST` and `CUTTING` below), which differ from Compose.

---

## Settings

Set these in `.env`. Compose passes them on. A setting that is missing or empty uses its default.

Paper width, the extra feed length, the printer device, the broker login and the MQTT topic prefix can also be changed from the web panel, without restarting, when they are not set in the environment. Environment variables always win: a variable set in `.env` or Compose is shown read-only in the panel. Compose fills in `PAPER_WIDTH_MM`, `PRINTER_DEVICE`, `MQTT_BROKER`, `MQTT_USERNAME` and `MQTT_PASSWORD` even when `.env` leaves them out, so under Compose those five are read-only; set them in `.env`. See [Settings in the panel](#settings-in-the-panel).

**Broker**

| Variable | Default | Meaning |
|---|---|---|
| `MQTT_BROKER` | `your-broker-ip` with Compose, `localhost` with plain `docker run` | Broker address. The Compose value is a placeholder: set it, or the container retries forever and never connects. |
| `MQTT_PORT` | `1883` | Broker port. 8883 is usual for TLS. A bad value falls back to 1883. |
| `MQTT_USERNAME`, `MQTT_PASSWORD` | placeholder, required | Broker login. Compose requires `MQTT_PASSWORD`; a plain `docker run` starts without a login and logs a warning. |
| `MQTT_TLS` | off | `1` turns on TLS to the broker, using the system CA list. |
| `MQTT_TLS_CA` | system CAs | Path inside the container to a CA file, for a private CA. Mount it read-only. |
| `MQTT_TLS_INSECURE` | off | Skip the broker name check. Lab use only. A warning is logged. |
| `MQTT_TOPIC_PREFIX` | `printer` | One setting for every topic: it builds `<prefix>/commands`, `<prefix>/availability`, `<prefix>/paper`, `<prefix>/paper_low`, `<prefix>/last_error`, `<prefix>/dropped_total` and `<prefix>/failed_total`. Change it per printer when two share a broker, see [Two printers on two systems](#two-printers-on-two-systems). |
| `MQTT_TOPIC` | `<prefix>/commands` | Topic that print jobs arrive on. Overrides the prefix for this topic only. |
| `MQTT_AVAILABILITY_TOPIC` | `<prefix>/availability` | Online/offline topic. Overrides the prefix for this topic only. |
| `MQTT_PAPER_TOPIC`, `MQTT_PAPER_LOW_TOPIC` | `<prefix>/paper`, `<prefix>/paper_low` | Paper sensor topics. Override the prefix for these topics only. |
| `MQTT_LAST_ERROR_TOPIC`, `MQTT_DROPPED_TOTAL_TOPIC`, `MQTT_FAILED_TOTAL_TOPIC` | `<prefix>/last_error`, `<prefix>/dropped_total`, `<prefix>/failed_total` | Topics for [dropped and failed jobs](#dropped-and-failed-jobs). Override the prefix for these topics only. |

Most installs only set `MQTT_TOPIC_PREFIX`. The single-topic variables are there for a broker that needs an unusual layout; leave them empty otherwise.

**Printer and paper**

| Variable | Default | Meaning |
|---|---|---|
| `PRINTER_DEVICE` | `/dev/usb/lp1` | The printer's device file. `PAPER_DEVICE` is accepted as an alias when `PRINTER_DEVICE` is not set. A value saved from the panel must be an existing character device; a regular file is accepted only under `/tmp`, which is how the smoke test runs without hardware. A value set here or in `.env` is used as given. |
| `PRINTER_NAME` | `ReceiptPrinter` | Name the panel puts in its test message. It is also the default Home Assistant device name (`HA_DEVICE_NAME` overrides that). It does not name a queue: the image has no print server. |
| `BOOT_RECEIPT` | `1` | Print a short "online" receipt after the first broker connection whose command subscription was granted, so a boot is confirmed on paper. `0` turns the paper receipt off; the log still says the server is online. |
| `FEED_DIST` | `0` with Compose, `2` with plain `docker run` | How many extra paper feeds after each receipt. Each is about 3 mm. |
| `CUTTING` | `0` with Compose, `1` with plain `docker run` | `0` no cut. `1` cut after each page. `2` cut at the end of the job. |
| `BLANK_SPACE` | `1` | `1` does not feed blank space at the end of a receipt. `0` feeds it. |
| `CASH_DRAWER1`, `CASH_DRAWER2` | `0` | `0` off. `1` open the drawer before printing. `2` open it after. |
| `PAPER_WIDTH_MM` | `48` | Paper width: `48`, `58` or `80`. This also picks the print area. See [Paper width](#paper-width). |
| `EXTRA_FEED_MM` | `0` | Extra paper to feed after each page, in millimetres, before the cut. Use it for a printer that needs a little more clearance. `0` adds nothing. |
| `RASTER_WIDTH_PX` | empty | Print area in dots. Leave it empty: `PAPER_WIDTH_MM` sets it (384 for 48 and 58 mm paper, 576 for 80 mm). |
| `RASTER_HEIGHT_PX` | `480` | Longest receipt in dot lines. 480 is about 60 mm. See [Long receipts](#long-receipts). |
| `RASTER_DPI_X`, `RASTER_DPI_Y` | `203` | Print resolution. |

**Queue and limits**

| Variable | Default | Meaning |
|---|---|---|
| `PRINT_QUEUE_SIZE` | `16` | Jobs that may wait behind the one printing. When full, the newest message is dropped. |
| `MAX_JOBS_PER_MINUTE` | `30` | Jobs accepted per minute. The rest are dropped and reported. |

A number that is not a whole number, or is too small, is ignored and the default is used. A line in the log says so.

The handler's 1 MiB message check is a backstop, not a memory bound: paho
buffers the whole MQTT packet before the handler can inspect its payload. On
Mosquitto, also set [`message_size_limit 1048576`](./docs/mqtt-broker-acls.md#bound-the-message-size)
in the broker configuration so an oversized publish is dropped before it is
delivered.

**Web panel**

| Variable | Default | Meaning |
|---|---|---|
| `ADMIN_USER`, `ADMIN_PASS` | `admin`, required | Panel login. |
| `WEB_PUBLISH_BIND` | `0.0.0.0` | Compose only. Host address the panel port is published on. `127.0.0.1` means this machine only. |
| `WEB_TLS_CERT` / `WEB_TLS_KEY` | off | Paths inside the container to a certificate and its key. Set both to serve the panel over HTTPS. See [Turn on HTTPS](#turn-on-https). |
| `WEB_BIND` | `0.0.0.0` | Address the panel listens on inside the container. Leave it alone with Docker's normal networking. |
| `LOGIN_MAX_FAILURES` | `5` | Wrong passwords in a row for one login name from one address before that pair is locked out. A correct password is always accepted. `0` turns the lockout off. |
| `LOGIN_LOCKOUT_SECONDS` | `60` | How long the lockout lasts. |
| `TEST_PRINT_COOLDOWN` | `10` | Seconds you must wait between tests. `0` turns it off. **Send Test Print** and **Send Test Message** share this cooldown. |

**Container (Compose only)**

| Variable | Default | Meaning |
|---|---|---|
| `MEM_LIMIT` | `512m` | Memory ceiling for the container. Lower it to `384m` on a board with 512 MB of RAM or less. |

**Home Assistant**

| Variable | Default | Meaning |
|---|---|---|
| `HA_DISCOVERY` | on | Publish retained discovery configs so Home Assistant creates the device and its sensors. See [Discovery](#discovery-automatic-entities). |
| `HA_DISCOVERY_PREFIX` | `homeassistant` | Discovery topic prefix. Change only if your Home Assistant uses another one. |
| `HA_DEVICE_NAME` | `PRINTER_NAME` | Name of the device in Home Assistant. Set it per instance when two printers share a broker. |
| `HA_NODE_ID` | derived from `MQTT_TOPIC` | Fixed discovery entity prefix. Set it so broker ACLs stay valid when the command topic changes. |

### Settings in the panel

The panel can change these values, so a plain `docker run` install can set them there instead of in a `.env` (`ADMIN_PASS` is still required at start):

- paper width, extra feed length, printer device
- MQTT broker, username and password
- the MQTT topic prefix, which builds all seven topics

Paper width and the device take effect on the next print. A device chosen in the panel is also read by the entrypoint at the next container start, which grants its group (or uses the root fallback); until then, if the app user cannot write it, prints fail with a permission error and a restart fixes that. A broker, login or topic change reconnects within a couple of seconds; the log says `Settings changed: ...`. Home Assistant discovery is republished on that reconnect. If your broker ACL names the discovery prefix, remember that changing the topic prefix changes it too, unless `HA_NODE_ID` is set.

Values are stored in `/app/data/settings.json` inside the container (`SETTINGS_FILE` overrides that path, which is mainly useful for tests). `docker-compose.yml` mounts a named volume there, so they survive `docker compose up -d` and `docker compose down`; `docker compose down -v` removes them. Without Compose, mount a directory at `/app/data` yourself.

**The environment always wins.** If a variable is set and not empty in Compose or `.env`, the panel shows that field as "set in the environment" and cannot change it. The panel fills in the rest.

The saved file contains the MQTT password and is written mode 600, readable only by the app user. The panel shows it to the logged-in admin, like every other setting, so keep the panel on localhost or behind HTTPS. There is no separate panel password for settings; it uses `ADMIN_USER` / `ADMIN_PASS`.

**Send Test Message** in the panel publishes one print job through the broker, so it exercises the login, the topic and the network path, not just the device.

### How jobs are handled

- Jobs print one at a time, in the order they arrive. A slow print never stalls the MQTT connection.
- If `PRINT_QUEUE_SIZE` jobs are already waiting, or more than `MAX_JOBS_PER_MINUTE` came in the last minute, the **newest** message is dropped. A warning is logged and the drop is [published to MQTT](#dropped-and-failed-jobs).
- On `docker stop` the job being printed gets up to 10 seconds to finish. Jobs still waiting are discarded and logged.
- If the broker is down when the container starts, it keeps trying with a growing delay. It also reconnects by itself after an outage.

### Paper width

Set **`PAPER_WIDTH_MM`** in `.env` (or in `docker-compose.yml`) and restart the container, or, when it is not set in the environment, change it in the panel and print again:

```
PAPER_WIDTH_MM=80
```

The setting also picks the print area. A "58 mm" roll prints a 48 mm area, using the same 384 dots as 48 mm paper. An 80 mm roll prints 72 mm.

| Value | Print area | Dots | Typical printer |
|---|---|---|---|
| `48` (default) | 48 mm | 384 | ZJ-58 / POS58 |
| `58` | 48 mm | 384 | "58 mm" printers, which print a 48 mm area |
| `80` | 72 mm | 576 | ZJ-80 and other 80 mm printers |

Any other value is ignored and 48 is used, with a line in the log.

A change saved while a receipt is printing applies to the next receipt. The job in flight keeps the paper width it started with, so its PDF, raster width and band size stay consistent.

**48 mm and 58 mm have been tested on real printers. 80 mm has not.** It is covered by unit tests only. If a receipt comes out cut off or too narrow, set `PAPER_WIDTH_MM` back to `48` and open an issue.

### Long receipts

By default a receipt is at most 480 dot lines, about 60 mm. That is the title, the divider and about 10 lines of message text. If the message is longer, the lines that do not fit are dropped from the bottom (the title and first lines are always kept, so the receipt never loses its top), and the log says:

`Receipt is too long for RASTER_HEIGHT_PX=480; dropping the last N message line(s) from the bottom`

To print longer receipts, raise `RASTER_HEIGHT_PX` in `.env` (for example `1600` for about 200 mm), then run `docker compose up -d` again. Nothing is published to MQTT when a receipt is cut. Only the log shows it.

---

## Two printers on two systems

Run one container per printer. The printers can be on two machines or on one;
either way each container has its own web panel, settings volume and memory
limit. They share a broker, so every topic must be different, or the printers
read each other's jobs and overwrite each other's retained state.

**One host per printer.** Clone this repo on each machine and use the same
`docker-compose.yml`. Only `.env` and the device mapping differ.

`.env` on the first host:

```bash
MQTT_BROKER=192.0.2.10
MQTT_USERNAME=printer_one
MQTT_PASSWORD=broker-password-one
MQTT_TOPIC_PREFIX=printer_one
PRINTER_DEVICE=/dev/usb/lp0
PRINTER_NAME=ReceiptPrinter
HA_DEVICE_NAME=Printer one
ADMIN_PASS=panel-password-one
```

`.env` on the second host is the same with `printer_two` and its own
passwords. The device can stay `/dev/usb/lp0`; the machines are separate.

`docker-compose.override.yml` on each host:

```yaml
services:
  printmqttify:
    devices: ["/dev/usb/lp0:/dev/usb/lp0"]
```

Both panels can use port 8080, since they are different machines. Run
`docker compose up -d` on each host.

If both printers are on one machine, put both services in one Compose file,
give the second host port `8081:8080` and the second printer's device, and
copy the second `.env` values into that service. The rest of this section
still applies.

Two USB printers on one machine appear as `/dev/usb/lp0` and `/dev/usb/lp1`,
and the numbers can swap after a reboot. Point each container at a udev
symlink (for example `/dev/printer_one`) instead of a number, or check the
numbers after every reboot.

**Broker logins and ACL.** Give each container its own broker login instead of one shared account. Mosquitto can then keep each login inside its own topic prefix, so a mistake on one printer cannot print on, or silence, the other.

`/etc/mosquitto/conf.d/printers.conf`:

```conf
allow_anonymous false
password_file /etc/mosquitto/passwd
acl_file /etc/mosquitto/acl
```

`/etc/mosquitto/acl`:

```conf
# One login per printer. Each one may use its own topic tree and write only
# its own Home Assistant discovery configs. The discovery prefix is
# "receiptmqtt_" plus the command topic lowercased, with every run of
# characters other than a-z/0-9 replaced by "_" (leading/trailing "_"
# dropped): printer_one/commands -> receiptmqtt_printer_one_commands, and
# Kitchen-Printer/commands -> receiptmqtt_kitchen_printer_commands. The
# startup log and the panel's settings page print the exact ACL line.
user printer_one
topic readwrite printer_one/#
topic write homeassistant/+/receiptmqtt_printer_one_commands/+/config

user printer_two
topic readwrite printer_two/#
topic write homeassistant/+/receiptmqtt_printer_two_commands/+/config

# Home Assistant reads every printer (including discovery) and may publish
# print jobs only
user ha
topic read #
topic write +/commands
```

If you do not want to compute the discovery prefix at all, one line per printer is enough, because everything that printer writes under `homeassistant` is discovery output:

```conf
user printer_one
topic readwrite printer_one/#
topic write homeassistant/+/+/+/config
```

The trade-off: any printer login may then also write the other printer's discovery configs, so a bug or a leaked credential could add or change entities in Home Assistant. It still cannot print on, or silence, the other printer, because print and sensor topics stay inside each login's own tree. Use the longer line above if you want that separation too.

A publish the ACL denies is dropped without an error, and current Mosquitto builds do not log a "Denied PUBLISH" line for it. A broken discovery ACL therefore shows up as entities that never appear, not as a message. Test by attaching a subscriber first and then letting the app reconnect.

Home Assistant fixes the shape of a discovery topic: it must be `<prefix>/<component>/[<node>/]<entity>/config`. A printer cannot get a flatter or separately named subtree under `homeassistant`, so a topic change would not remove that shape; the only choice is what the node segment is called and how the ACL matches it.

The node follows the command topic, so changing the topic prefix from the panel changes the ACL line it needs. Either update the ACL, or set `HA_NODE_ID` to a fixed value such as `printer_one_commands` and write `homeassistant/+/receiptmqtt_printer_one_commands/+/config` in the ACL; then prefix changes never touch the ACL again.

A longer walkthrough, with the topic names, both ACL options and the checks, is in [`docs/mqtt-broker-acls.md`](./docs/mqtt-broker-acls.md).

Create the three logins and reload the broker:

```bash
sudo mosquitto_passwd -c /etc/mosquitto/passwd printer_one
sudo mosquitto_passwd /etc/mosquitto/passwd printer_two
sudo mosquitto_passwd /etc/mosquitto/passwd ha
sudo systemctl reload mosquitto
```

Home Assistant needs nothing per printer: discovery creates one device per command topic. Give each instance its own `HA_DEVICE_NAME` so the two devices are easy to tell apart. See [Home Assistant](#home-assistant).

**Memory.** A container uses about 100-150 MB. One printer per 512 MB board is comfortable. If both printers share one machine, allow at least 1 GB.

---

## Security

Read this before you leave the panel or the broker open on your network.

| What | Default | What to do |
|---|---|---|
| **Who may print** | Anyone who can publish to the command topic prints. The container does not check who sent a message. | In your broker, allow only Home Assistant to publish to `printer/commands`, and only this container to publish to the other `printer/` topics. This is set up in the broker, not here. |
| **Broker login and print jobs** | Plain MQTT on port 1883. The password and every message can be read on the network. | Use a TLS listener: `MQTT_PORT=8883`, `MQTT_TLS=1`, and `MQTT_TLS_CA` for a private CA. The container logs a warning at start when there is no login, or when TLS is off and the broker is not on this machine. |
| **Web panel** | Plain HTTP, published on every interface. The password can be read on the network. | [Turn on HTTPS](#turn-on-https), or set `WEB_PUBLISH_BIND=127.0.0.1` and reach the panel through an SSH tunnel. A note is logged at start whenever the panel is plain HTTP and `WEB_BIND` is not loopback. The container cannot see `WEB_PUBLISH_BIND`, so the note also appears when the port is published on `127.0.0.1` only. |
| **Panel password guessing** | 5 wrong passwords for one login name from one address lock that pair out for 60 seconds; a correct password is always accepted. | Use a long, unique `ADMIN_PASS`. Behind a reverse proxy all users share the proxy's address, but each login name is counted separately. |
| **Test print** | One test per 10 seconds: **Send Test Print** and **Send Test Message** share the cooldown. The button sends a header that other websites cannot add. | If you call `/test-print` or `/test-message` with curl, add `-H "X-Requested-With: PrintMQTTify"`. |
| **Flooding** | At most 16 jobs wait and 30 are accepted per minute, counted for all senders together (MQTT does not tell the container who sent a message). Each message is cut to 65,536 characters and to the lines that fit on one receipt before any drawing starts, and one over 1 MiB is rejected. Every drop is logged and published to `printer/last_error`. | Lower `PRINT_QUEUE_SIZE` or `MAX_JOBS_PER_MINUTE` if you want it stricter, and set the broker's `message_size_limit` (see [`docs/mqtt-broker-acls.md`](./docs/mqtt-broker-acls.md#bound-the-message-size)) so a huge packet is refused before the container buffers it. |
| **Container rights** | The app runs as an unprivileged user with almost all Linux capabilities dropped. | If the device file is not group-writable on the host, the app runs as root instead and logs a warning. Make the device mode `660` and group `lp` on the host to avoid that. |

No print server runs in the container. Receipts are rendered to ESC/POS by
the app and written to `PRINTER_DEVICE` directly, and the availability check
opens that device itself, so there is no queue, no port 631 and no CUPS
process to secure.

---

### Turn on HTTPS

The panel serves HTTPS when you give it a certificate and key. Without them it serves plain HTTP.

**1. Make a certificate.** Run this on the host, in the folder with `docker-compose.yml`. Add your host name or IP after `certs` if you use one.

```bash
scripts/make-cert.sh certs printer.local
```

It writes `certs/panel.crt` and `certs/panel.key`. The certificate is left readable by everyone (mode 644); the key is mode 600 and owned by uid/gid 10001, the container's unprivileged app user, so only the panel can read it. If you run the script as a normal user and it cannot change ownership, it prints the `sudo chown 10001:10001 certs/panel.key` command to run. To use your own certificate instead, skip this step.

**2. Mount the folder and set two lines in `.env`.** In `docker-compose.override.yml` add `volumes: ["./certs:/certs:ro"]` under the service. In `.env`:

```
WEB_TLS_CERT=/certs/panel.crt
WEB_TLS_KEY=/certs/panel.key
```

**3. Restart** with `docker compose up -d`, then open `https://<host>:8080`.

| You see | It means | Do this |
|---|---|---|
| Browser warns about the certificate | It is self-signed. | Accept it once, or import `panel.crt` into your browser. |
| Log says "not readable by the app user" | The files are missing or the key is private to another user. | Check the mount path. The certificate must be readable (mode 644); the key must be mode 600 and owned by uid 10001 (run `sudo chown 10001:10001 certs/panel.key`). Until then the panel stays on plain HTTP. |
| Log says "Using plain HTTP" | Only one of the two settings is set, or the cert or key file cannot be read. | Set both, and make the cert readable by the app user and the key owned by uid 10001. |

With curl, add `--cacert certs/panel.crt`. The MQTT connection has its own TLS settings; see `MQTT_TLS` above.

## If something looks wrong

Run `docker logs printmqttify_container`.

| You see | It means | Do this |
|---|---|---|
| `Wrote N ESC/POS bytes to /dev/usb/lpN.` | The job reached the printer. | Nothing. If paper did not move, check the cable and that the printer is on. |
| `Error printing job: ...` | The job failed, often because the device path is wrong. | Check `PRINTER_DEVICE` and the `devices:` line match. See [`docs/troubleshooting.md`](./docs/troubleshooting.md). |
| `Device busy (attempt 1/8); retrying shortly` | Something else was using the printer for a moment. | Nothing. It retries for about 2 seconds. |
| `Receipt is too long for RASTER_HEIGHT_PX...` | The receipt is too long; its bottom lines were dropped. | See [Long receipts](#long-receipts). |
| `WARNING: print queue full ...` | Jobs arrive faster than they print. | Send fewer, or raise `PRINT_QUEUE_SIZE`. |
| `WARNING: more than 30 jobs in a minute ...` | Too many messages in one minute. | Find what is sending them, or raise `MAX_JOBS_PER_MINUTE`. |
| `Error decoding JSON` or `Missing 'printer_name'` | The message was refused. | Fix the payload. Compare it with the example in [Printing a message](#printing-a-message). |
| `Cannot reach MQTT broker ...; retrying in Ns` | The broker address, port or network is wrong, or the broker is down. | Check `MQTT_BROKER` and `MQTT_PORT`. |
| `Failed to connect, return code 4` (or `5`) | The broker refused the login (4) or the account is not allowed (5). | Check `MQTT_USERNAME` and `MQTT_PASSWORD`. |
| `No paper status from ... (printer may be unidirectional)` | The printer does not answer the paper query. | Printing is fine. The paper sensors stay empty. |
| `Printer device check failed for ...` | Opening the device failed for a reason other than a missing node or a device in use. | Check the device path and permissions; see [`docs/troubleshooting.md`](./docs/troubleshooting.md). |
| `WARNING: ... is not writable by the unprivileged 'receipt' user` | The app is running as root. | See the container rights row in [Security](#security). |
| `WARNING: connecting to the MQTT broker without a username and password` | No broker login is set. | Set `MQTT_USERNAME` and `MQTT_PASSWORD`. |

The paper sensors and the availability topic:

| Topic value | It means |
|---|---|
| `printer/availability` is `online` | The container is running, its printer device opens (or is busy with a job), and the broker granted the command subscription, so jobs can arrive. |
| `printer/availability` is `offline` | The container stopped, the device file is missing or not accessible (for example, the printer was unplugged), or the broker refused the command subscription. The last case is retried every 30 seconds and clears when the ACL is fixed and the broker grants it. `offline` does not detect a printer that is plugged in but switched off or jammed. |
| `printer/paper` is `ON` / `OFF` | Paper present / out of paper. |
| `printer/paper_low` is `ON` / `OFF` | The near-end sensor has tripped / has not. Some printers have no such sensor and always say `OFF`. |

The printer is asked about paper every 60 seconds. When it does not answer, the last value stays.

---

## Home Assistant

### Discovery (automatic entities)

The container publishes retained Home Assistant discovery configs on every MQTT connect, so the printer appears as one device with these entities, with no YAML:

| Entity | Type | Source topic |
|---|---|---|
| Paper | problem binary sensor | `printer/paper` |
| Paper low | problem binary sensor | `printer/paper_low` |
| Availability | connectivity binary sensor | `printer/availability` |
| Last error | sensor (`dropped` or `failed`, JSON attributes) | `printer/last_error` |
| Dropped jobs | sensor, total increasing | `printer/dropped_total` |
| Failed jobs | sensor, total increasing | `printer/failed_total` |

The discovery id is derived from the command topic (`printer/commands` becomes `receiptmqtt_printer_commands_*`), so two printers with different topics on one broker do not collide; Home Assistant builds entity ids from the device and entity names (see [Entity ids](#entity-ids)). Set `HA_DEVICE_NAME` per instance to give them distinct names in Home Assistant, and `HA_NODE_ID` if you want the prefix fixed (see the ACL note under [Two printers on two systems](#two-printers-on-two-systems)). `HA_DISCOVERY=0` turns discovery off; the topics keep working and you can add the entities by hand (see [Entity ids](#entity-ids)).

Changing the topic prefix in the panel moves the entity prefix on the next reconnect and clears the old retained availability and discovery configs, so Home Assistant does not keep showing the old entities.

The startup log and the panel's settings page print the exact broker ACL line for the current prefix, for example `topic write homeassistant/+/receiptmqtt_printer_commands/+/config`.

### Entity ids

Discovery names the entities Paper, Paper low, Availability, Last error,
Dropped jobs and Failed jobs on the printer's device. Home Assistant builds
the entity id from the device name and the entity name, so with the default
device name (`ReceiptPrinter`) they are `binary_sensor.receiptprinter_paper`,
`binary_sensor.receiptprinter_paper_low` and so on. If you set
`HA_DEVICE_NAME`, check the ids under Settings → Devices & Services and
adjust the examples below.

If you set `HA_DISCOVERY=0`, nothing is created automatically. Add MQTT
entities yourself with the topics and payloads on this page; discovery uses
the same values.

### Dropped and failed jobs

Jobs the printer never printed are published, not just logged. Topics (all retained):

| Topic | Payload |
|---|---|
| `printer/last_error` | JSON: `timestamp` (UTC ISO 8601), `kind` (`dropped` = queue full or too many jobs per minute, `failed` = the job raised or the message was refused), `message`, `dropped_total`, `failed_total`. |
| `printer/dropped_total` | Integer, jobs dropped since the container started. |
| `printer/failed_total` | Integer, jobs that failed or were refused since the container started. |

`last_error` is retained, so Home Assistant still shows the most recent problem after a restart. The next error replaces it.

- `message` holds at most the first 40 characters of the job title and, for failures, a short error text. The message body is never published.
- The counters start at `0` when the container starts. They are published again, with their current values, each time the container reconnects to the broker.
- A message that is not valid JSON, is not a JSON object, or has no `printer_name` is refused. It counts as `failed` and shows up in `last_error`.
- You can rename the topics with `MQTT_LAST_ERROR_TOPIC`, `MQTT_DROPPED_TOTAL_TOPIC`, `MQTT_FAILED_TOTAL_TOPIC`, `MQTT_PAPER_TOPIC` and `MQTT_PAPER_LOW_TOPIC` (see [Settings](#settings)).
- If the broker cannot be reached, the error is logged and printing carries on.

Discovery creates Last error, Dropped jobs and Failed jobs from these topics. Last error shows `dropped` or `failed` and keeps the JSON as attributes, so an automation can read `message` or the counters. The entity ids are listed under [Entity ids](#entity-ids).

### Printing a message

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

`title` prints bold above a divider, `message` below it, wrapped to the roll width.

- `printer_name` must be in the payload but does not pick a printer. Every job goes to `PRINTER_DEVICE`. Use `ReceiptPrinter`.
- Line breaks in `message` are kept. Runs of spaces and tabs become one space, so you cannot indent.
- The title is one line. Line breaks in it become spaces.
- Letters, numbers, accented Western letters, curly quotes and dashes print. Emoji and non-Latin scripts do not: they come out as placeholder marks.
- Messages over 65,536 characters are cut.
- Retained messages on the command topic are ignored. Publish with `retain: false`, as above.

### Notify when the paper runs out

These examples use the default entity ids. If yours differ, pick the entity
in the automation editor instead of pasting the id.

Paste into a new automation via **⋮ → Edit in YAML**.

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

### Notify when it is running low, and print a reminder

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

Three things worth knowing:

- The `last_triggered` templates reference the automation's own entity ID, which Home Assistant derives from the alias. If you rename the automation, update the template — otherwise it evaluates to `0`, the condition always passes, and you lose the cooldown.
- Sensors are polled every 60 seconds, so `for: 1 minute` means up to two minutes before a notification fires.
- The low-paper automation checks the printer is not *already* out, so you do not get both notifications at once.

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

The paper sensors go `unavailable` when the container is down or the printer's device node (for example `/dev/usb/lp1`) is gone. This automation cannot see a printer that is plugged in but jammed or switched off.

---

---

## Credits & thanks

This project wouldn't exist without the starting points these two gave it — huge thanks to both:

- **[Aesgarth/PrintMQTTify](https://github.com/Aesgarth/PrintMQTTify)** — an MQTT-to-CUPS print client, released under Creative Commons Zero v1.0 (CC0-1.0).
- **[klirichek/zj-58](https://github.com/klirichek/zj-58)** — the ZJ-58/ZJ-80 CUPS driver; [`app/escpos.py`](./app/escpos.py) is a Python port of its ESC/POS output logic. Licensed BSD-2-Clause, © Aleksey N. Vinogradov (klirichek); the notice is kept in [`LICENSE.zj-58`](./LICENSE.zj-58). Thank you for reverse-engineering these printers.

If you find this useful, please go star both repositories above.

---

---

## A note on AI assistance

Parts of this fork — code, configuration, and documentation — were written with the help of generative AI. Everything in here was reviewed, tested against real hardware, and corrected by a human before being committed; nothing was accepted on the model's say-so. Hardware debugging notes are in [`docs/hardware-notes.md`](./docs/hardware-notes.md).

---

## License

This project is BSD 2-Clause, © rosco@rosco.cloud; see [`LICENSE`](./LICENSE). Upstream PrintMQTTify code is Creative Commons Zero v1.0 (CC0-1.0). The Python port of the ZJ-58/ZJ-80 ESC/POS output logic ([`app/escpos.py`](./app/escpos.py)) remains BSD-2-Clause, © Aleksey N. Vinogradov (klirichek), under the terms in [`LICENSE.zj-58`](./LICENSE.zj-58).
