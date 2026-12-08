# Troubleshooting

Start with the log:

```bash
docker logs printmqttify_container
```

The log-line table in the [README](../README.md#troubleshooting) covers the common messages.

## The panel does not open

- Check the container is running: `docker ps` and `docker logs printmqttify_container`.
- The container does not start without `ADMIN_PASS`. Set it in `.env`.
- Log in with `ADMIN_USER` (default `admin`) and `ADMIN_PASS`.
- After 5 wrong passwords in a row the panel answers `Too many wrong passwords; try again later` for 60 seconds.
- **Send Test Print** and **Send Test Message** answer "wait Ns" if pressed again within 10 seconds (`TEST_PRINT_COOLDOWN`).
- If you set `WEB_PUBLISH_BIND=127.0.0.1`, the panel is reachable only from the Docker host.

## Nothing prints

1. Each printed job logs `Wrote N ESC/POS bytes to /dev/usb/lpN.` If you see `Error printing job: ...` instead, the device path is wrong or busy. The failure is also published to `<prefix>/last_error`.
2. Check the device inside the container:

   ```bash
   docker exec printmqttify_container sh -c 'echo $PRINTER_DEVICE; ls -l "$PRINTER_DEVICE"'
   ```

   The path must match the `devices:` mapping, and `ls -l` must show a `c` (character device). If you have more than one USB printer, see [hardware-notes.md](./hardware-notes.md).
3. Open `http://<host-ip>:8080/status` (logged in). It returns `online`, `device` and, when known, `mqtt_online`:
   - `online: false` with `No such file or directory`: the device is gone (unplugged or wrong `lpN`).
   - `online: false` with `Permission denied`: make the device group-writable on the host (mode `660`).
   - `online: true` but `mqtt_online: false`: the broker refused the command subscription. Fix the ACL; see [mqtt-broker-acls.md](./mqtt-broker-acls.md). The app retries every 30 seconds.

## Messages do not arrive

- Check `MQTT_BROKER`, `MQTT_PORT`, `MQTT_USERNAME` and `MQTT_PASSWORD`.
- Publish to the topic the container listens on (`<prefix>/commands`, default `printer/commands`). The panel home page shows it.
- Publish with `retain` off; retained messages are ignored.
- `Error decoding JSON` or `Missing 'printer_name'` means the message was refused. It is also published to `<prefix>/last_error`.
- Publish a test message (see the README) and watch the log for `Received message on topic ...` followed by `Printed N ESC/POS bytes.`
