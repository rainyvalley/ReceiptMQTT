#!/bin/bash
set -u

# No print server runs in this image. The MQTT handler renders each receipt
# to ESC/POS itself and writes the bytes straight to PRINTER_DEVICE, so the
# entrypoint only checks the panel credential, prepares the data volume (and
# the panel TLS files) and drops privileges before starting the two processes.

# ADMIN_PASS is the panel's HTTP Basic password. The panel refuses to start
# without it as well; failing here gives a clearer message and a non-zero exit.
if [ -z "${ADMIN_PASS:-}" ]; then
  echo "ADMIN_PASS is not set; the control panel would have no login password. Refusing to start."
  exit 1
fi

# Settings saved from the web panel go here. A named volume is created
# root-owned by Docker, so hand it to the app user before the panel starts.
# chmod first (while it is still root's), then chown, so no extra capability
# is needed beyond CHOWN.
mkdir -p /app/data
chmod 700 /app/data 2>/dev/null || true
if chown receipt:receipt /app/data 2>/dev/null; then
  echo "Data volume ready for the panel's settings."
else
  echo "WARNING: /app/data is not owned by 'receipt'; settings saved from the panel may not persist."
fi

# Run the app as the unprivileged "receipt" user. It needs write access to
# the printer device: take the device's own group id (it is the host's, so it
# may differ from anything in this image). If the device still is not
# writable, say so and fall back to root so an existing install keeps printing.
APP_USER=receipt
PRINTER_DEVICE=${PRINTER_DEVICE:-${PAPER_DEVICE:-/dev/usb/lp1}}
APP_GROUPS=""
if [ -e "$PRINTER_DEVICE" ]; then
  DEVICE_GID=$(stat -c %g "$PRINTER_DEVICE")
  # never hand the app root's group
  [ "$DEVICE_GID" != "0" ] && APP_GROUPS="$DEVICE_GID"
fi
# --clear-groups: there is no "lp" group in the image any more, and the user
# must not drift back to whatever supplementary groups the base happens to
# carry. The device group is passed explicitly when there is one.
AS_APP=(setpriv --reuid="$APP_USER" --regid="$APP_USER" --clear-groups)
if [ -n "$APP_GROUPS" ]; then
  AS_APP=(setpriv --reuid="$APP_USER" --regid="$APP_USER" --groups "$APP_GROUPS")
fi
if [ -e "$PRINTER_DEVICE" ] && ! "${AS_APP[@]}" test -w "$PRINTER_DEVICE"; then
  echo "WARNING: $PRINTER_DEVICE is not writable by the unprivileged '$APP_USER' user; running the app as root. Make the device group-writable on the host (for example mode 660, group lp) to drop root."
  AS_APP=()
fi

# Start the web control panel (gunicorn, one worker: the login lockout and
# test-print cooldown are kept in that process).
# HTTPS is opt-in: set both WEB_TLS_CERT and WEB_TLS_KEY (paths inside the
# container). With neither set the panel stays plain HTTP. A half-set or
# unreadable pair is logged as a warning and the panel falls back to plain HTTP.
TLS_ARGS=()
if [ -n "${WEB_TLS_CERT:-}" ] || [ -n "${WEB_TLS_KEY:-}" ]; then
  if [ -z "${WEB_TLS_CERT:-}" ] || [ -z "${WEB_TLS_KEY:-}" ]; then
    echo "WARNING: set both WEB_TLS_CERT and WEB_TLS_KEY. Using plain HTTP."
  elif ! "${AS_APP[@]}" test -r "$WEB_TLS_CERT" || ! "${AS_APP[@]}" test -r "$WEB_TLS_KEY"; then
    echo "WARNING: the HTTPS cert or key is missing or not readable by the app user. Using plain HTTP."
  else
    TLS_ARGS=(--certfile "$WEB_TLS_CERT" --keyfile "$WEB_TLS_KEY")
    echo "Control panel will use HTTPS."
  fi
fi
# --no-control-socket: gunicorn's control interface is unused here, and its
# default socket sits in $HOME (still /root for this unprivileged user), so
# every start logged "Control server error: [Errno 13] ... /root/.gunicorn".
echo "Starting web control panel..."
"${AS_APP[@]}" python3 -u -m gunicorn --chdir /app --bind "${WEB_BIND:-0.0.0.0}:8080" "${TLS_ARGS[@]}" \
  --workers 1 --threads 4 --timeout 30 --access-logfile - --no-control-socket \
  web_control_panel:app &

# Start the MQTT handler (-u: its stdout is a pipe; unbuffered so prints
# appear in docker logs immediately)
# exec: python becomes PID 1 so it receives docker's SIGTERM (bash as PID 1
# ignores it). setpriv execs
# the program, so it stays PID 1. A failing handler simply exits non-zero,
# which is what the container reports.
echo "Starting MQTT handler..."
exec "${AS_APP[@]}" python3 -u /app/printer_mqtt_handler.py
