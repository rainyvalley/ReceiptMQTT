# Broker access (Mosquitto ACLs)

How to set up broker logins so each printer can use its own topics and publish Home Assistant discovery. Names like `printer_one`, `ha` and `<password>` are examples; use your own.

## Topics each printer uses

All topics come from `MQTT_TOPIC_PREFIX` (default `printer`). For a printer with the prefix `printer_one`:

| Topic | Direction | Purpose |
|---|---|---|
| `printer_one/commands` | in | Print jobs. The only topic the app subscribes to. |
| `printer_one/availability` | out | `online` / `offline`. Also the MQTT last will. |
| `printer_one/paper`, `printer_one/paper_low` | out | Paper sensors. |
| `printer_one/last_error` | out | Last dropped or failed job. |
| `printer_one/dropped_total`, `printer_one/failed_total` | out | Job counters. |
| `homeassistant/...` | out | Retained discovery configs. |

The printer login needs `readwrite` on its own tree (`printer_one/#`). If the broker refuses the command subscription, the log says `ERROR: the broker refused the subscription to printer_one/commands`, availability goes `offline`, and the app retries every 30 seconds. Once the ACL is fixed and the broker reloaded, printing resumes without a restart.

## Bound the message size

Set a per-message limit on the broker so oversized messages are dropped before they reach the container:

```conf
# Mosquitto: refuse messages larger than 1 MiB
message_size_limit 1048576
```

## Discovery topic names

Discovery configs are published at:

```
homeassistant/<component>/receiptmqtt_<node>/<entity>/config
```

- `<component>` is `binary_sensor` (availability, paper, paper_low) or `sensor` (last_error, dropped_total, failed_total).
- `<node>` is the command topic in lower case, with every run of characters other than `a-z` and `0-9` replaced by `_` and leading/trailing `_` removed. `printer_one/commands` gives `printer_one_commands`.
- `HA_NODE_ID`, if set, replaces the derived node. It is normalised the same way (`Home Node` becomes `home_node`). Set it to keep the ACL unchanged when the topic prefix changes.

The six config topics for `printer_one/commands`:

```
homeassistant/binary_sensor/receiptmqtt_printer_one_commands/availability/config
homeassistant/binary_sensor/receiptmqtt_printer_one_commands/paper/config
homeassistant/binary_sensor/receiptmqtt_printer_one_commands/paper_low/config
homeassistant/sensor/receiptmqtt_printer_one_commands/last_error/config
homeassistant/sensor/receiptmqtt_printer_one_commands/dropped_total/config
homeassistant/sensor/receiptmqtt_printer_one_commands/failed_total/config
```

The startup log and the panel's settings page show the exact ACL line for the current settings.

## Set up the broker

`/etc/mosquitto/conf.d/printers.conf`:

```conf
allow_anonymous false
password_file /etc/mosquitto/passwd
acl_file /etc/mosquitto/acl
message_size_limit 1048576
```

Create the logins:

```bash
sudo mosquitto_passwd -c /etc/mosquitto/passwd printer_one
sudo mosquitto_passwd /etc/mosquitto/passwd printer_two
sudo mosquitto_passwd /etc/mosquitto/passwd ha
```

Then write one of the two ACLs below to `/etc/mosquitto/acl` and reload the broker:

```bash
sudo systemctl reload mosquitto
```

### ACL option 1: each printer writes only its own discovery

```conf
user printer_one
topic readwrite printer_one/#
topic write homeassistant/+/receiptmqtt_printer_one_commands/+/config

user printer_two
topic readwrite printer_two/#
topic write homeassistant/+/receiptmqtt_printer_two_commands/+/config

# Home Assistant reads everything and may publish print jobs only
user ha
topic read #
topic write +/commands
```

### ACL option 2: one wildcard per printer

```conf
user printer_one
topic readwrite printer_one/#
topic write homeassistant/+/+/+/config
```

Simpler, but each printer login can also write the other printer's discovery configs. It still cannot print on, or change the sensors of, the other printer.

## Check that it works

Subscribe first, then make the app reconnect (restart the container, or save a setting in its panel). The app republishes discovery on every connect:

```bash
mosquitto_sub -h <mqtt-broker> -u ha -P <password> \
  -t 'homeassistant/+/+/+/config' -v -W 8
```

Expect six retained lines per printer. A denied publish may not show in the broker log, so check by what arrives.

Wildcards must fill a whole topic level: `homeassistant/+/receiptmqtt_+/+/config` is invalid.

Send a print job as the Home Assistant login:

```bash
mosquitto_pub -h <mqtt-broker> -u ha -P <password> \
  -t printer_one/commands \
  -m '{"printer_name": "ReceiptPrinter", "title": "Test", "message": "Hello"}'
```

Test the discovery ACL as the printer login, with a non-JSON payload and no retain, so Home Assistant does not create an entity from it:

```bash
mosquitto_pub -h <mqtt-broker> -u printer_one -P <password> \
  -t homeassistant/sensor/receiptmqtt_printer_one_commands/aclprobe/config \
  -m "acl probe"
```

## When the topic prefix changes

Changing `MQTT_TOPIC_PREFIX` (in `.env` or the panel) changes the discovery topics and the ACL line they need. Either update the ACL, or set `HA_NODE_ID` (for example `HA_NODE_ID=printer_one_commands`) so the discovery topics stay the same.

After an ACL change, reload the broker (`sudo systemctl reload mosquitto` or `pkill -HUP mosquitto`). The app republishes discovery on its next reconnect.

## Two printers on one broker

Give each printer its own login, topic prefix and discovery line. See [Two printers](../README.md#two-printers) in the README.
