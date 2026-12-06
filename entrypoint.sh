#!/bin/bash
set -u

# No print server runs in this image. The MQTT handler renders each receipt
# to ESC/POS itself and writes the bytes straight to PRINTER_DEVICE, so the
# entrypoint only checks the panel credential, prepares the data volume (and
# the panel TLS files) and drops privileges before starting the two processes.

# --- helpers ---------------------------------------------------------------
# Defined before the run-only guard below so the test suite can source this
# file and exercise them without starting anything.

# settings.json is written by whichever user the panel ran as. When the
# printer device is not writable the app runs as root (the documented
# fallback), so the file is root:root 0600 and the next start, as 'receipt',
# cannot read it: the handler and the panel both abort and the container
# restart-loops. Hand the file - and any temp file an interrupted save left
# behind - to the app user too, not just the directory.
repair_settings_ownership() {
  local settings_file=${SETTINGS_FILE:-/app/data/settings.json}
  local settings_dir settings_path before after
  settings_dir=$(dirname "$settings_file")
  for settings_path in "$settings_file" "$settings_dir"/.settings-*; do
    [ -e "$settings_path" ] || continue
    # chmod/chown on a symlink would fix whatever it points at (or follow it
    # out of the data volume), and the panel may later replace or remove the
    # link. Say so instead of silently changing the target.
    if [ -L "$settings_path" ]; then
      echo "WARNING: refusing to repair ownership of symlink $settings_path; the settings file must be a regular file."
      continue
    fi
    before=$(stat -c '%u:%g:%a' "$settings_path" 2>/dev/null)
    if chmod 600 "$settings_path" 2>/dev/null \
        && chown "${APP_USER:-receipt}:${APP_USER:-receipt}" \
                 "$settings_path" 2>/dev/null; then
      after=$(stat -c '%u:%g:%a' "$settings_path" 2>/dev/null)
      # Every start used to log "Repaired ownership" even when the file was
      # already correct, which made a real repair indistinguishable in the
      # logs from the normal case.
      if [ "$before" != "$after" ]; then
        echo "Repaired ownership of $settings_path for the app user."
      fi
    else
      echo "WARNING: $settings_path cannot be handed to '${APP_USER:-receipt}'; the panel may not be able to read or save settings."
    fi
  done
}

# The printer device the app will use when the environment does not set one:
# a value saved from the panel in settings.json. A plain 'docker run' install
# can choose its device from the panel (README "Settings in the panel"), and
# the entrypoint must then grant that device's group (or use the root
# fallback) or every print fails with EACCES.
saved_printer_device() {
  python3 - "$1" <<'PY'
import json
import sys
try:
    with open(sys.argv[1], encoding="utf-8") as fh:
        data = json.load(fh)
except (OSError, ValueError):
    data = None
# A list, string or null is valid JSON but has no .get(); treat it like any
# other unusable document instead of letting AttributeError escape.
value = data.get("PRINTER_DEVICE") if isinstance(data, dict) else None
if isinstance(value, str) and value.strip():
    print(value.strip())
PY
}

# True when gunicorn will be able to load the cert/key pair. Readability was
# checked separately; this catches a readable but broken or mismatched pair,
# which used to leave the panel dead while the handler kept the container
# "Up" (the old entrypoint never noticed gunicorn exiting).
tls_pair_loads() {
  python3 -c 'import ssl, sys; ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(sys.argv[1], sys.argv[2])' "$1" "$2" 2>/dev/null
}

# Wait for one of the two processes to exit, stop the other, and return the
# first one's status so the caller exits non-zero. Previously gunicorn was an
# unsupervised background child: a panel boot failure left it dead (and
# unreaped) while the handler kept PID 1 alive, so nothing restarted and the
# admin had no UI.
supervise() {
  local panel_pid=$1 handler_pid=$2 status
  wait -n "$panel_pid" "$handler_pid"
  status=$?
  if kill -0 "$panel_pid" 2>/dev/null; then
    echo "MQTT handler exited (status $status); stopping the web control panel."
  else
    echo "Web control panel exited (status $status); stopping the MQTT handler."
  fi
  kill -TERM "$panel_pid" "$handler_pid" 2>/dev/null || true
  wait "$panel_pid" 2>/dev/null || true
  wait "$handler_pid" 2>/dev/null || true
  return "$status"
}

# ---------------------------------------------------------------------------

# Sourced by the tests for the helpers above; do not start anything.
if [ "${BASH_SOURCE[0]}" != "$0" ]; then
  return 0
fi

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

APP_USER=receipt
repair_settings_ownership

# Run the app as the unprivileged "receipt" user. It needs write access to
# the printer device: take the device's own group id (it is the host's, so it
# may differ from anything in this image). If the device still is not
# writable, say so and fall back to root so an existing install keeps printing.
if [ -z "${PRINTER_DEVICE:-}" ] && [ -z "${PAPER_DEVICE:-}" ]; then
  SETTINGS_FILE=${SETTINGS_FILE:-/app/data/settings.json}
  SAVED_DEVICE=$(saved_printer_device "$SETTINGS_FILE")
  if [ -n "$SAVED_DEVICE" ]; then
    PRINTER_DEVICE=$SAVED_DEVICE
    echo "Using the printer device saved from the panel: $PRINTER_DEVICE"
  fi
fi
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
# container). With neither set the panel stays plain HTTP. A half-set,
# unreadable or unloadable pair is logged as a warning and the panel falls
# back to plain HTTP.
TLS_ARGS=()
if [ -n "${WEB_TLS_CERT:-}" ] || [ -n "${WEB_TLS_KEY:-}" ]; then
  if [ -z "${WEB_TLS_CERT:-}" ] || [ -z "${WEB_TLS_KEY:-}" ]; then
    echo "WARNING: set both WEB_TLS_CERT and WEB_TLS_KEY. Using plain HTTP."
  elif ! "${AS_APP[@]}" test -r "$WEB_TLS_CERT" || ! "${AS_APP[@]}" test -r "$WEB_TLS_KEY"; then
    echo "WARNING: the HTTPS cert or key is missing or not readable by the app user. Using plain HTTP."
  elif ! tls_pair_loads "$WEB_TLS_CERT" "$WEB_TLS_KEY"; then
    echo "WARNING: the HTTPS cert or key could not be loaded (broken or mismatched files). Using plain HTTP."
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
PANEL_PID=$!

# Start the MQTT handler (-u: its stdout is a pipe; unbuffered so prints
# appear in docker logs immediately).
echo "Starting MQTT handler..."
"${AS_APP[@]}" python3 -u /app/printer_mqtt_handler.py &
HANDLER_PID=$!

# docker stop -> SIGTERM. Forward it (bash as PID 1 otherwise ignores the
# default action) so the handler announces "offline" and finishes the current
# job, then exit 0.
# shellcheck disable=SC2064  # expanded when the trap fires, not now
trap 'kill -TERM "$PANEL_PID" "$HANDLER_PID" 2>/dev/null || true
      wait "$PANEL_PID" 2>/dev/null || true
      wait "$HANDLER_PID" 2>/dev/null || true
      exit 0' TERM INT

# If either process dies - a panel that could not bind or load its TLS pair,
# an OOM-killed worker, a handler crash - stop the other and exit with that
# status so Docker's restart policy (or a plain docker run operator) sees it.
supervise "$PANEL_PID" "$HANDLER_PID"
STATUS=$?
exit "$STATUS"
