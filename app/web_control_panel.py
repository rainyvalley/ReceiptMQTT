"""Web control panel for PrintMQTTify.

Endpoints:
  /            status, test print and the settings form
  /status      device probe merged with the handler's live MQTT state, as JSON
  /settings    GET current values, POST changes (paper, broker, login, topics,
               device)
  /test-print  write the escpos selftest raster straight to PRINTER_DEVICE
  /test-message  publish a print job through the broker (end-to-end check)

The panel is the only network-facing surface besides MQTT: the image runs no
print server. It is protected with HTTP Basic auth using ADMIN_USER /
ADMIN_PASS and speaks plain HTTP unless WEB_TLS_CERT and WEB_TLS_KEY are set
(then the entrypoint serves HTTPS); otherwise put a reverse proxy with TLS in
front of it, or keep it on localhost. Repeated wrong passwords from one
address are locked out for a while, and /test-print has a cooldown.

TLS is switched on by entrypoint.sh, and its shell test is authoritative:
HTTPS is used exactly when both WEB_TLS_CERT and WEB_TLS_KEY are non-empty.
tls_paths() and startup_warnings() below must agree with that test (and are
tested against it), because a mismatch would either advertise plain HTTP while
gunicorn serves HTTPS or the reverse.

The settings form stores paper width, printer device, broker login and the
MQTT topic prefix in one JSON file. Environment variables set in Compose/.env still
win and are shown read-only, so the form only replaces editing `.env` for
values that are not set there.

The entrypoint serves this module with gunicorn (ONE worker: the lockout and
cooldown state live in this process). `python3 web_control_panel.py` still
starts Flask's development server, for local use only.
"""

import functools
import hmac
import json
import os
import threading
import time
from datetime import datetime

import escpos
import printer_mqtt_handler as handler
import settings_store

from flask import Flask, render_template, request, jsonify, Response

app = Flask(__name__)


@app.after_request
def security_headers(response):
    """Anti-framing/nosniff headers on every panel response.

    Without frame-ancestors a hostile page could overlay the panel and click
    its buttons for a logged-in admin. /settings carries the MQTT password,
    so it must not be cached by a shared proxy or the browser.
    """
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Content-Security-Policy",
                                 "frame-ancestors 'none'")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    if request.path.startswith("/settings"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.errorhandler(settings_store.SettingsUnreadable)
def unreadable_settings(error):
    """Explain an unreadable settings file instead of a generic 500.

    Nearly every endpoint calls effective(): the page, /settings, /status and
    both test buttons. A corrupt or unreadable file would otherwise fail all
    of them with Flask's stock HTML error page, which names neither the file
    nor the fix. Return the store's message; API callers also get JSON.
    """
    message = str(error)
    if request.path in ("/", "/index.html"):
        return Response(message + "\n", 503, mimetype="text/plain")
    return jsonify({"saved": False, "error": message, "settings": None}), 503


panel_admin_user = os.getenv("ADMIN_USER", "admin")
panel_admin_pass = os.environ.get("ADMIN_PASS", "")
if not panel_admin_pass:
    raise SystemExit("ADMIN_PASS is not set; control panel cannot start safely.")

def _env_number(name, default, minimum=0):
    """Integer env var; unset, junk or too-small values use the default."""
    return settings_store.env_int(name, default, minimum)


# Login lockout: this many wrong passwords for one username from one address
# within the window locks that pair out for LOCKOUT_SECONDS. A correct
# password is always accepted. Set LOGIN_MAX_FAILURES=0 to turn it off.
LOGIN_MAX_FAILURES = _env_number("LOGIN_MAX_FAILURES", 5)
LOGIN_WINDOW_SECONDS = 300
LOCKOUT_SECONDS = _env_number("LOGIN_LOCKOUT_SECONDS", 60, minimum=1)
# Minimum gap between two test prints (seconds). 0 turns it off.
TEST_PRINT_COOLDOWN = _env_number("TEST_PRINT_COOLDOWN", 10)

_THROTTLE_LOCK = threading.Lock()
_failures = {}          # (address, username) -> [times of recent failures]
_locked_until = {}      # (address, username) -> time the lockout ends
_last_test_print = [None]
MAX_TRACKED_ADDRESSES = 1024
# One address may only fill this much of _failures with invented usernames.
# Without a per-address share, one peer could cycle through thousands of
# names and evict every other counter, including the admin account's.
MAX_TRACKED_PER_ADDRESS = 32


def _lockout_key(addr, username):
    """Login bookkeeping is per address *and* username.

    Keyed on the address alone, any unauthenticated peer could lock the
    administrator out of the panel, and every username behind one address
    (a shared proxy or NAT) shared a single failure budget.
    """
    return (addr, username)


def reset_state():
    """Forget lockouts and the test-print cooldown (used by tests)."""
    with _THROTTLE_LOCK:
        _failures.clear()
        _locked_until.clear()
        _last_test_print[0] = None


def _lockout_remaining(key):
    """Seconds left on this address/username's lockout (0 = not locked)."""
    if LOGIN_MAX_FAILURES <= 0:
        return 0
    with _THROTTLE_LOCK:
        end = _locked_until.get(key)
        if end is None:
            return 0
        left = end - time.monotonic()
        if left <= 0:
            del _locked_until[key]
            _failures.pop(key, None)
            return 0
        return int(left) + 1


def _record_failure(key):
    if LOGIN_MAX_FAILURES <= 0:
        return
    addr, username = key
    now = time.monotonic()
    with _THROTTLE_LOCK:
        if key not in _failures:
            # Forget expired counters first: they are the cheapest to drop
            # and keep a long-running panel from looking full.
            for stale in [k for k, times in _failures.items()
                          if not times
                          or now - times[-1] >= LOGIN_WINDOW_SECONDS]:
                del _failures[stale]
            # One address may not fill the shared table with invented
            # usernames. The admin account is exempt so its own lockout
            # cannot be starved by the flood.
            if (username != panel_admin_user
                    and sum(1 for k in _failures if k[0] == addr)
                    >= MAX_TRACKED_PER_ADDRESS):
                return
            if len(_failures) >= MAX_TRACKED_ADDRESSES:
                # Make room without letting attacker-controlled filler evict
                # a live counter - above all the admin account's.
                same_addr = [k for k in _failures
                             if k[0] == addr and k[1] != panel_admin_user]
                others = [k for k in _failures if k[1] != panel_admin_user]
                if same_addr or others:
                    del _failures[(same_addr or others)[0]]
                elif username == panel_admin_user:
                    # Only admin counters are left; a new admin counter may
                    # still replace the oldest one.
                    del _failures[next(iter(_failures))]
                else:
                    # Never let a non-admin name displace the admin's
                    # counter.
                    return
        recent = [t for t in _failures.get(key, [])
                  if now - t < LOGIN_WINDOW_SECONDS]
        recent.append(now)
        _failures[key] = recent
        if len(recent) >= LOGIN_MAX_FAILURES:
            if key not in _locked_until:
                # A fresh lock: keep the map bounded too, dropping expired
                # entries first so a live lock is not evicted needlessly.
                for stale in [k for k, end in _locked_until.items()
                              if end <= now]:
                    del _locked_until[stale]
                if len(_locked_until) >= MAX_TRACKED_ADDRESSES:
                    victims = [k for k in _locked_until
                               if k[1] != panel_admin_user]
                    del _locked_until[(victims
                                       or list(_locked_until))[0]]
            _locked_until[key] = now + LOCKOUT_SECONDS
            print(f"Control panel: {len(recent)} wrong passwords for "
                  f"{username!r} from {addr}; "
                  f"locked out for {LOCKOUT_SECONDS}s")


def _record_success(key):
    with _THROTTLE_LOCK:
        _failures.pop(key, None)
        _locked_until.pop(key, None)


def tls_paths(env=None):
    """(cert, key) from WEB_TLS_CERT / WEB_TLS_KEY, or None for plain HTTP.

    This mirrors entrypoint.sh's shell test exactly - both variables must be
    non-empty - because that test is what decides whether gunicorn is started
    with --certfile/--keyfile.
    """
    env = os.environ if env is None else env
    cert = (env.get("WEB_TLS_CERT") or "").strip()
    key = (env.get("WEB_TLS_KEY") or "").strip()
    return (cert, key) if cert and key else None


def startup_warnings(env=None):
    """Plain-language notes about the panel's exposure (printed at start).

    Shares tls_paths() with the server setup, so "HTTPS is on" here and in
    entrypoint.sh cannot drift apart.
    """
    env = os.environ if env is None else env
    paths = tls_paths(env)
    if paths:
        return []
    cert = (env.get("WEB_TLS_CERT") or "").strip()
    key = (env.get("WEB_TLS_KEY") or "").strip()
    if bool(cert) != bool(key):
        return ["WARNING: set both WEB_TLS_CERT and WEB_TLS_KEY to turn on "
                "HTTPS; only one is set."]
    bind = web_bind(env)
    if bind in ("127.0.0.1", "::1", "localhost"):
        return []
    return [
        "NOTE: the control panel speaks plain HTTP, so its password is "
        "readable by anyone on the network path. Set WEB_TLS_CERT and "
        "WEB_TLS_KEY for HTTPS, keep it on localhost "
        f"(WEB_PUBLISH_BIND=127.0.0.1) or use a TLS reverse proxy (listening on {bind})."]


CSRF_HEADER_VALUE = "PrintMQTTify"


def check_auth(username, password):
    # constant-time compares on bytes: compare_digest raises TypeError on a
    # str with non-ASCII characters (Basic auth is latin-1-decoded), so
    # encode first. '&' (not `and`) so both fields are always compared.
    return hmac.compare_digest(username.encode(), panel_admin_user.encode()) & \
        hmac.compare_digest(password.encode(), panel_admin_pass.encode())


def current_device():
    """The device path in force now (panel changes apply without a restart)."""
    return settings_store.effective()["PRINTER_DEVICE"]


def new_mqtt_client():
    """paho client for both 1.x and 2.x; the handler owns the client setup."""
    return handler.new_mqtt_client()


def publish_test_message(config=None, payload=None, timeout=10):
    """Publish one print job through the configured broker; returns the topic.

    This is the same path real jobs take: broker login, TLS if configured,
    command topic, then the handler prints it. It proves the MQTT side works,
    which the panel's own test print (device only) cannot.
    """
    config = config or settings_store.effective()
    if payload is None:
        payload = json.dumps({
            "printer_name": os.getenv("PRINTER_NAME") or "ReceiptPrinter",
            "title": "PrintMQTTify test",
            "message": "Published from the control panel at "
                       + datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        })
    client = new_mqtt_client()
    if config["MQTT_USERNAME"] and config["MQTT_PASSWORD"]:
        client.username_pw_set(config["MQTT_USERNAME"],
                               config["MQTT_PASSWORD"])
    handler.configure_tls(client)
    # paho's third positional argument is the keepalive, not a connect
    # deadline; passing `timeout` there left a black-holed broker to the OS
    # TCP timeout, tying up one of the four gunicorn threads. Set the
    # library's own socket timeout instead and keep a normal keepalive.
    client.connect_timeout = timeout
    client.connect(config["MQTT_BROKER"], handler.broker_port, keepalive=60)
    client.loop_start()
    try:
        info = client.publish(config["MQTT_TOPIC"], payload, qos=1)
        rc = getattr(info, "rc", 0)
        if rc not in (0, None):
            raise RuntimeError(f"broker refused the publish (rc={rc})")
        info.wait_for_publish(timeout)
        # wait_for_publish() only waits; it does not tell the caller that the
        # broker acknowledged. Without this check a timed-out test would be
        # reported as sent when nothing reached the broker.
        if not info.is_published():
            raise RuntimeError("broker did not acknowledge the test message "
                               f"within {timeout}s")
    finally:
        # disconnect() first: loop_stop() joins the network thread with no
        # timeout, and closing the connection wakes it instead of letting a
        # stuck reconnect hold the request past gunicorn's timeout.
        client.disconnect()
        client.loop_stop()
    return config["MQTT_TOPIC"]


def apply_local_settings():
    """Keep this process's paper profile in step with the settings file."""
    config = settings_store.effective()
    # Validated like the handler: an invalid environment override falls back
    # to 48 instead of raising a 500 on every panel request.
    escpos.apply_paper_width(
        escpos.paper_width_mm({"PAPER_WIDTH_MM": config["PAPER_WIDTH_MM"]}))
    return config


def device_probe():
    """(online, detail) for the printer device right now.

    There is no queue to ask: ESC/POS bytes go straight to PRINTER_DEVICE, so
    opening the device is the only device status that reflects reality. EBUSY
    counts as online (a job is using it); see handler.printer_device_status().
    """
    return handler.printer_device_status(current_device())


# The handler's availability poller rewrites this every 60s. Older state is
# ignored: a stopped handler must not keep /status saying "online". Newer is
# ignored too, beyond a small clock skew: a future timestamp (clock step)
# would otherwise stay "fresh" forever after the handler died.
HANDLER_STATUS_MAX_AGE = 180
HANDLER_STATUS_MAX_SKEW = 60


def handler_status():
    """The handler process's last written live state, or None.

    /status runs in the web process and cannot read the handler's globals.
    Missing, corrupt and stale files all read as None so an operator never
    sees a fabricated status.
    """
    path = settings_store.runtime_status_path()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    updated = data.get("updated")
    if not isinstance(updated, (int, float)):
        return None
    age = time.time() - updated
    if age > HANDLER_STATUS_MAX_AGE or age < -HANDLER_STATUS_MAX_SKEW:
        return None
    return data


def _unauthorized():
    return Response(
        "Authentication required", 401,
        {"WWW-Authenticate": 'Basic realm="PrintMQTTify"'})


def require_auth(f):
    @functools.wraps(f)
    def decorated(*args, **kwargs):
        addr = request.remote_addr or "?"
        auth = request.authorization
        # A browser's first request has no header at all, and only Basic
        # carries a username/password pair; Bearer/Digest headers parse with
        # None fields. None of those is a wrong password, so they are not
        # counted.
        if auth is None or auth.type != "basic":
            return _unauthorized()
        username = auth.username or ""
        key = _lockout_key(addr, username)
        # Check the credentials *before* applying the lockout: a correct
        # password is never refused, so an unauthenticated peer sending wrong
        # guesses cannot lock the administrator out of the panel. Keying the
        # bookkeeping on the username too keeps one user's guesses from
        # burning another user's budget behind the same address.
        if check_auth(username, auth.password or ""):
            _record_success(key)
            return f(*args, **kwargs)
        left = _lockout_remaining(key)
        if left:
            return Response("Too many wrong passwords; try again later", 429,
                            {"Retry-After": str(left)})
        _record_failure(key)
        return _unauthorized()
    return decorated


@app.route('/')
@require_auth
def index():
    """Render the main control panel."""
    return render_template(
        'index.html',
        mqtt_topic=settings_store.effective()["MQTT_TOPIC"])


@app.route('/status')
@require_auth
def status():
    """Device probe merged with the handler's subscription/availability state.

    Opening the device is not enough: when the broker refuses the command
    subscription the printer cannot receive a job, and the handler publishes
    a retained "offline" to Home Assistant. Report the same thing here rather
    than an "online" that disagrees with it.
    """
    online, detail = device_probe()
    body = {"online": online, "device": detail}
    runtime = handler_status()
    if runtime is not None:
        subscribed = runtime.get("subscription_ok") is True
        body["mqtt_online"] = subscribed
        if not subscribed:
            body["online"] = False
    return jsonify(body)


@app.route('/test-print', methods=['POST'])
@require_auth
def test_print():
    """Print the internal test pattern directly to the printer device.

    Runs the same selftest raster the app prints, byte-for-byte, straight to
    the device: there is no print queue in the image, and the bytes the
    printer needs are ESC/POS the app builds itself.
    """
    # Browsers replay cached Basic credentials on cross-site form POSTs, so
    # any page the admin visits could fire prints (CSRF). Two checks: fetch
    # metadata marks cross-site requests, and a custom header (which a
    # cross-site page cannot add without the browser asking us first) is
    # required. The panel's own page sends it; curl users add
    # -H "X-Requested-With: PrintMQTTify".
    if request.headers.get("Sec-Fetch-Site", "same-origin") not in (
            "same-origin", "none"):
        return jsonify({"success": False,
                        "error": "cross-site request refused"}), 403
    if request.headers.get("X-Requested-With") != CSRF_HEADER_VALUE:
        return jsonify({"success": False,
                        "error": "missing X-Requested-With header"}), 403
    wait = _cooldown_claim()
    if wait:
        return jsonify({"success": False,
                        "error": f"test print was just sent; wait {wait}s"}
                       ), 429, {"Retry-After": str(wait)}
    try:
        apply_local_settings()
        settings = escpos.EscposSettings.from_env(settings_store.runtime_env())
        pbm = escpos.selftest_pbm()
        escpos_bytes, _pages = escpos.render_all(pbm, settings)
        device = current_device()
        n = handler.write_device_retrying(device, escpos_bytes)
        return jsonify({"success": True,
                        "output": f"wrote {n} bytes to {device}"})
    except OSError as e:
        device = current_device()
        print(f"Test print failed: {device}: {e}")
        return jsonify({"success": False,
                        "error": f"{device}: {e}"}), 502


def _settings_guard():
    """CSRF response for a settings POST, or None when it may proceed."""
    if request.headers.get("Sec-Fetch-Site", "same-origin") not in (
            "same-origin", "none"):
        return jsonify({"saved": False,
                        "error": "cross-site request refused"}), 403
    if request.headers.get("X-Requested-With") != CSRF_HEADER_VALUE:
        return jsonify({"saved": False,
                        "error": "missing X-Requested-With header"}), 403
    return None


@app.route('/settings')
@require_auth
def get_settings():
    """Current values, environment locks, and the discovery ACL hint."""
    config = apply_local_settings()
    node = handler.discovery_object_id(
        handler.discovery_node(config['MQTT_TOPIC']))
    locked = settings_store.locked()
    return jsonify({"settings": config,
                    "locked": locked,
                    "topics": {key: config[key]
                               for key in settings_store.TOPIC_KEYS},
                    "topic_overrides": sorted(
                        key for key in settings_store.TOPIC_KEYS if locked[key]),
                    "file": settings_store.SETTINGS_FILE,
                    "paper_width_mm": escpos.PAPER_WIDTH_MM,
                    "print_area_mm": escpos.PRINT_AREA_MM,
                    "discovery": {
                        "enabled": handler.HA_DISCOVERY,
                        "prefix": handler.HA_DISCOVERY_PREFIX,
                        "node": node,
                        "acl": handler.discovery_acl(
                            handler.discovery_node(config['MQTT_TOPIC'])),
                    }})


@app.route('/settings', methods=['POST'])
@require_auth
def save_settings():
    """Store panel changes. Environment-locked fields are left alone."""
    refused = _settings_guard()
    if refused is not None:
        return refused
    values = {key: request.form.get(key, "")
              for key in settings_store.KEYS if key in request.form}
    if not values:
        return jsonify({"saved": False,
                        "errors": ["no settings were submitted"]}), 400
    try:
        result = settings_store.update(values)
    except OSError as e:
        return jsonify({"saved": False,
                        "error": f"could not write settings: {e}"}), 500
    if not result["saved"]:
        return jsonify(result), 400
    apply_local_settings()
    result["settings"] = settings_store.effective()
    result["locked"] = settings_store.locked()
    return jsonify(result)


@app.route('/test-message', methods=['POST'])
@require_auth
def test_message():
    """Publish a test job through the broker, so the whole MQTT path runs."""
    refused = _settings_guard()
    if refused is not None:
        return refused
    wait = _cooldown_claim()
    if wait:
        return jsonify({"success": False,
                        "error": f"a test was just sent; wait {wait}s"}
                       ), 429, {"Retry-After": str(wait)}
    apply_local_settings()
    try:
        topic_used = publish_test_message()
    except Exception as e:
        print(f"Test message failed: {e}")
        return jsonify({"success": False,
                        "error": f"could not publish: {e}"}), 502
    return jsonify({"success": True,
                    "output": f"published a test message to {topic_used}"})


def _cooldown_claim():
    """0 and records the time if a test print may go now, else seconds to wait."""
    if TEST_PRINT_COOLDOWN <= 0:
        return 0
    now = time.monotonic()
    with _THROTTLE_LOCK:
        last = _last_test_print[0]
        if last is not None and now - last < TEST_PRINT_COOLDOWN:
            return int(TEST_PRINT_COOLDOWN - (now - last)) + 1
        _last_test_print[0] = now
        return 0


def web_bind(env=None):
    """Address the panel binds to: WEB_BIND, default 0.0.0.0 (unchanged)."""
    env = os.environ if env is None else env
    return (env.get("WEB_BIND") or "").strip() or "0.0.0.0"


for _line in startup_warnings():
    print(_line)


if __name__ == '__main__':
    app.run(host=web_bind(), port=8080, ssl_context=tls_paths())