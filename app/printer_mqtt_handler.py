try:
    import paho.mqtt.client as mqtt
except ImportError:  # imported for pipeline unit use (tests) without broker deps
    mqtt = None
import collections
import errno
import os
import re
import select
import stat
import subprocess
import sys
import tempfile
import time
import threading
try:
    from reportlab.pdfgen import canvas
    from reportlab.lib.pagesizes import mm
    from reportlab.pdfbase import pdfmetrics
    from reportlab.lib.utils import simpleSplit
except ImportError:  # pipeline unit use without reportlab installed
    canvas = None
    pdfmetrics = None
    simpleSplit = None
    mm = 2.834645669  # points per mm, reportlab's conversion
import json
import queue
import signal
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import escpos
import settings_store


def _paper_width(config):
    """PAPER_WIDTH_MM from settings, checked: 48/58/80, else 48 with a log.

    A panel value is validated by settings_store, but an environment override
    is not. escpos.paper_width_mm() is the same guard the CLI uses, so a typo
    in .env falls back to 48 instead of raising at import and crash-looping
    the handler.
    """
    return escpos.paper_width_mm({"PAPER_WIDTH_MM": config["PAPER_WIDTH_MM"]})


def _raster_width(profile):
    """Raster width for one job: RASTER_WIDTH_PX override, else the profile.

    Snapshotting this together with the paper profile keeps the PDF page,
    the ghostscript -g width and the ESC/POS band cap on one paper width;
    apply_runtime_settings() may change the globals on another thread.
    """
    return _env_int("RASTER_WIDTH_PX", profile.width_px)


def _env_int(name, default, minimum=1):
    """Integer env var; unset, junk or below-minimum values fall back to the default."""
    return settings_store.env_int(name, default, minimum)


def _env_bool(name, default=False, env=None):
    """Boolean env var: 1/true/yes/on and 0/false/no/off; unset/empty/junk -> default."""
    raw = (os.environ if env is None else env).get(name)
    if raw is None or not raw.strip():
        return default
    value = raw.strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    print(f"Ignoring invalid {name}={raw!r}; using {default}")
    return default


# Broker, login, printer device and paper width come from the panel settings
# file, with environment variables (Compose/.env) taking precedence. The
# panel can change them at runtime; see apply_runtime_settings().
# Topic setting -> module global. MQTT_TOPIC is the command topic itself; the
# others follow the `<suffix>_topic` naming. Both this table and RECONNECT_KEYS
# are derived from settings_store.TOPIC_KEYS so a new topic cannot be added in
# one place and forgotten in another.
TOPIC_GLOBALS = {
    "MQTT_TOPIC": "topic",
    **{key: f"{suffix}_topic"
       for key, suffix in settings_store.TOPIC_SUFFIXES.items()
       if key != "MQTT_TOPIC"},
}

# Keys whose change needs a new broker connection rather than just new
# values for the next job: login details, and the topics (the subscription,
# the last will and the retained availability move with them).
RECONNECT_KEYS = ("MQTT_BROKER", "MQTT_USERNAME", "MQTT_PASSWORD",
                  *settings_store.TOPIC_KEYS)

_CONFIG = settings_store.effective()
broker = _CONFIG["MQTT_BROKER"]
username = _CONFIG["MQTT_USERNAME"] or None
password = _CONFIG["MQTT_PASSWORD"] or None
printer_device = _CONFIG["PRINTER_DEVICE"]
for _key, _global in TOPIC_GLOBALS.items():
    globals()[_global] = _CONFIG[_key]
del _key, _global
escpos.apply_paper_width(_paper_width(_CONFIG))

# Home Assistant MQTT discovery: every value the app publishes becomes a
# retained config, so the device shows up with its sensors without hand-
# written YAML. Opt out with HA_DISCOVERY=0; the topics below stay the same.
HA_DISCOVERY = _env_bool("HA_DISCOVERY", True)
HA_DISCOVERY_PREFIX = (os.getenv("HA_DISCOVERY_PREFIX") or "homeassistant").strip("/")
HA_DEVICE_NAME = (os.getenv("HA_DEVICE_NAME") or os.getenv("PRINTER_NAME")
                  or "ReceiptPrinter")
# Optional fixed entity prefix. Pinning it keeps broker ACLs valid when the
# command topic is changed from the panel; by default it follows the topic.
HA_NODE_ID = (os.getenv("HA_NODE_ID") or "").strip()


def discovery_node(topic_value=None):
    """Entity prefix for this instance: HA_NODE_ID, else the command topic.

    Two printers on one broker should use different command topics (see the
    README), which keeps their discovery entries apart.
    """
    if HA_NODE_ID:
        value = HA_NODE_ID
    else:
        value = topic if topic_value is None else topic_value
    return re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_") or "printer"


# One prefix owns every Home Assistant discovery topic and id, so the panel's
# ACL hint and the published configs cannot drift apart.
DISCOVERY_ID_PREFIX = "receiptmqtt"


def discovery_object_id(node=None):
    """Discovery identity for one instance, e.g. ``receiptmqtt_printer_commands``."""
    return f"{DISCOVERY_ID_PREFIX}_{node or discovery_node()}"


def discovery_acl(node=None):
    """Broker ACL line this instance needs to publish its discovery configs."""
    return (f"topic write {HA_DISCOVERY_PREFIX}/+/"
            f"{discovery_object_id(node)}/+/config")


def discovery_topics(node=None):
    """The retained discovery config topics for one instance prefix."""
    object_id = discovery_object_id(node)
    return [f"{HA_DISCOVERY_PREFIX}/{component}/{object_id}/{key}/config"
            for component, key in DISCOVERY_ENTITIES]


DISCOVERY_ENTITIES = (
    # component, object id
    ("binary_sensor", "availability"),
    ("binary_sensor", "paper"),
    ("binary_sensor", "paper_low"),
    ("sensor", "last_error"),
    ("sensor", "dropped_total"),
    ("sensor", "failed_total"),
)


def discovery_messages():
    """(topic, payload) retained Home Assistant discovery configs."""
    object_id = discovery_object_id()
    device = {
        "identifiers": [object_id],
        "name": HA_DEVICE_NAME,
        "manufacturer": "PrintMQTTify",
        "model": "ReceiptMQTT",
    }
    offline = {"topic": availability_topic,
               "payload_available": "online",
               "payload_not_available": "offline"}
    entities = [
        # An availability entity must not use itself as availability, or Home
        # Assistant would show "unavailable" instead of "offline".
        ("binary_sensor", "availability", "Availability", availability_topic,
         {"payload_on": "online", "payload_off": "offline",
          "device_class": "connectivity"}, None),
        # device_class problem wants ON = a problem: paper OFF is out of
        # paper, paper_low ON is the near-end sensor tripped. Same polarity
        # as the hand-written YAML in the README.
        ("binary_sensor", "paper", "Paper", paper_topic,
         {"payload_on": "OFF", "payload_off": "ON",
          "device_class": "problem"}, offline),
        ("binary_sensor", "paper_low", "Paper low", paper_low_topic,
         {"payload_on": "ON", "payload_off": "OFF",
          "device_class": "problem"}, offline),
        ("sensor", "last_error", "Last error", last_error_topic,
         {"value_template": "{{ value_json.kind }}",
          "json_attributes_topic": last_error_topic}, offline),
        ("sensor", "dropped_total", "Dropped jobs", dropped_total_topic,
         {"state_class": "total_increasing"}, offline),
        ("sensor", "failed_total", "Failed jobs", failed_total_topic,
         {"state_class": "total_increasing"}, offline),
    ]
    messages = []
    for component, key, name, state_topic, extra, availability in entities:
        payload = {
            "name": name,
            "unique_id": f"{object_id}_{key}",
            "state_topic": state_topic,
            "device": device,
        }
        payload.update(extra)
        if availability is not None:
            payload["availability"] = [availability]
        config_topic = (f"{HA_DISCOVERY_PREFIX}/{component}/"
                        f"{object_id}/{key}/config")
        messages.append((config_topic, payload))
    return messages

# Default receipt printer settings: ghostscript renders the reportlab PDF at
# 203 dpi into a 384 px wide raster (48 mm roll). The raster height is sized
# per receipt from the PDF page height; RASTER_HEIGHT_PX is a hard cap of
# 1600 lines, about 200 mm of paper (~40 lines of body text). generate_pdf
# never builds a page taller than it: extra message lines are dropped from
# the BOTTOM with a loud warning, so the title and first lines always print.
RASTER_DPI_X = _env_int("RASTER_DPI_X", 203)
RASTER_DPI_Y = _env_int("RASTER_DPI_Y", 203)
RASTER_WIDTH_PX = _env_int("RASTER_WIDTH_PX", escpos.PAPER_WIDTH_PX)
RASTER_HEIGHT_PX = _env_int("RASTER_HEIGHT_PX", 1600)


def apply_runtime_settings(env=None, client=None):
    """Re-read panel settings into this process; returns the keys that changed.

    Environment overrides are resolved by settings_store, so a value set in
    `.env` or Compose still wins over anything saved from the panel. When a
    client is given and a reconnect is needed, the retained "online" on the
    broker being left is turned into "offline" first: the settings watcher
    disconnects cleanly, and a clean DISCONNECT discards the last will.
    """
    global broker, username, password, printer_device, RASTER_WIDTH_PX
    global topic, availability_topic, paper_topic, paper_low_topic
    global last_error_topic, dropped_total_topic, failed_total_topic
    config = settings_store.effective(env)
    previous_availability = availability_topic
    changed = []

    if broker != config["MQTT_BROKER"]:
        broker = config["MQTT_BROKER"]
        changed.append("MQTT_BROKER")
    if (username or None) != (config["MQTT_USERNAME"] or None):
        username = config["MQTT_USERNAME"] or None
        changed.append("MQTT_USERNAME")
    if (password or None) != (config["MQTT_PASSWORD"] or None):
        password = config["MQTT_PASSWORD"] or None
        changed.append("MQTT_PASSWORD")

    # Swap the device and topic globals under the same lock the availability
    # poller uses for its paper read/publish. Otherwise a poll in flight can
    # read a half-swapped set (old device with the new paper topic, old
    # availability topic with a new paper topic) and publish across the two.
    with _AVAIL_LOCK:
        if printer_device != config["PRINTER_DEVICE"]:
            printer_device = config["PRINTER_DEVICE"]
            changed.append("PRINTER_DEVICE")
        for key, name in TOPIC_GLOBALS.items():
            if globals()[name] != config[key]:
                if client is not None:
                    # Drop discovery configs of the old entity prefix when the
                    # command topic moves. Availability is handled after the
                    # loop, because a broker/login change moves it to a
                    # different broker without changing the topic string.
                    if (key == "MQTT_TOPIC"
                            and discovery_node(globals()[name])
                            != discovery_node(config[key])):
                        for stale_topic in discovery_topics():
                            try:
                                info = client.publish(stale_topic, b"",
                                                      qos=1, retain=True)
                            except Exception as e:
                                print(f"Could not clear stale discovery "
                                      f"topic {stale_topic}: {e}")
                            else:
                                rc = getattr(info, "rc", 0)
                                if rc not in (0, None):
                                    print(f"Could not clear stale discovery "
                                          f"topic {stale_topic}: error {rc}")
                globals()[name] = config[key]
                changed.append(key)

        if client is not None and any(key in changed for key in RECONNECT_KEYS):
            # The watcher disconnects this client right after us; a clean
            # DISCONNECT makes the broker discard the will, so the retained
            # availability on the broker being left would stay "online"
            # forever. Publish "offline" to the topic in effect before the
            # change and wait briefly (as graceful_shutdown does) so it
            # reaches that broker.
            if previous_availability:
                try:
                    info = client.publish(previous_availability, "offline",
                                          qos=1, retain=True)
                    wait = getattr(info, "wait_for_publish", None)
                    if wait is not None:
                        try:
                            wait(2)
                        except TypeError:
                            wait()
                except Exception as e:
                    print(f"Could not publish offline before reconnecting: {e}")

    paper = _paper_width(config)
    if escpos.PAPER_WIDTH_MM != paper:
        escpos.apply_paper_width(paper)
        changed.append("PAPER_WIDTH_MM")

    width = _env_int("RASTER_WIDTH_PX", escpos.PAPER_WIDTH_PX)
    if RASTER_WIDTH_PX != width:
        RASTER_WIDTH_PX = width
    return changed

# DLE EOT 4 - real-time paper sensor status request. "Real-time" means the
# printer answers immediately rather than queueing the request behind print
# data, so this works even while a job is running.
PAPER_QUERY = b"\x10\x04\x04"

POLL_TIMEOUT = 0.25       # select wait per attempt
POLL_ATTEMPTS = 3         # <=0.75s total hold; jobs hitting EBUSY retry

# Subprocess ceiling. gs runs on the print worker thread: without a timeout a
# wedged child blocks the worker forever (every later receipt stuck behind it).
GS_TIMEOUT = 60


# Broker connection. Defaults are the historical behaviour: plain TCP 1883.
def _broker_port():
    port = _env_int("MQTT_PORT", 1883)
    if port > 65535:
        print(f"Ignoring MQTT_PORT={port} (maximum 65535); using 1883")
        return 1883
    return port


broker_port = _broker_port()


def new_mqtt_client():
    """A paho client using the version-1 callback convention.

    paho-mqtt 2.x wants CallbackAPIVersion as the first argument; 1.x (what
    the Alpine image ships) does not know it. The web panel reuses this so a
    test print goes through the same client setup as the handler.

    The outbound queue is bounded: paho's default of 0 is unbounded, so a
    stalled network thread plus a steady stream of availability publishes
    would grow memory without limit. publish() returns MQTT_ERR_QUEUE_SIZE
    once the bound is reached, which _safe_publish() reports.
    """
    if mqtt is None:
        raise RuntimeError("paho-mqtt is not installed")
    try:
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION1,
                             protocol=mqtt.MQTTv311)
    except AttributeError:
        # paho 1.x: VERSION1 does not exist / argument not accepted
        client = mqtt.Client(protocol=mqtt.MQTTv311)
    client.max_queued_messages = MAX_QUEUED_MESSAGES
    return client


def configure_tls(client, env=None):
    """Enable TLS on the client when MQTT_TLS is on; returns True if enabled.

    System CAs are used unless MQTT_TLS_CA names a CA bundle file.
    MQTT_TLS_INSECURE=1 skips hostname verification (certificates are still
    required to chain to the CA) - for lab brokers only. All opt-in.

    paho remembers TLS on the client and raises ValueError ("SSL/TLS has
    already been configured.") on any second tls_set(). This runs before
    every connect attempt and again when the panel changes the settings, so
    configure once per client; MQTT_TLS, MQTT_TLS_CA and MQTT_TLS_INSECURE
    come from the environment and cannot change while the process runs.
    """
    env = os.environ if env is None else env
    if not _env_bool("MQTT_TLS", False, env):
        return False
    if getattr(client, "_printmqttify_tls_configured", False) is True:
        return True
    ca = (env.get("MQTT_TLS_CA") or "").strip()
    if ca:
        client.tls_set(ca_certs=ca)
    else:
        client.tls_set()
    # Set only after tls_set() succeeded, so a failure (for example a CA
    # file that is not there yet) is retried on the next attempt.
    client._printmqttify_tls_configured = True
    if _env_bool("MQTT_TLS_INSECURE", False, env):
        client.tls_insecure_set(True)
        print("WARNING: MQTT_TLS_INSECURE is on; broker hostname is NOT verified")
    return True


# Jobs waiting behind the one being printed. When full, the NEWEST message
# is dropped (and counted) so the MQTT network thread never blocks.
PRINT_QUEUE_SIZE = _env_int("PRINT_QUEUE_SIZE", 16)
# Bounded paho outbound queue (paho's 0 means unbounded).
MAX_QUEUED_MESSAGES = _env_int("MAX_QUEUED_MESSAGES", 256)
# Jobs accepted per rolling minute; the rest are dropped and reported. Keeps a
# flood of messages from tying up the printer and ghostscript for hours.
MAX_JOBS_PER_MINUTE = _env_int("MAX_JOBS_PER_MINUTE", 30)
SHUTDOWN_JOIN_TIMEOUT = 10   # seconds to wait for the worker on exit
# Print a short "online" receipt after the first broker connection whose
# command subscription the broker granted.
# A missing device or empty paper only logs a failed job; the handler still
# comes online. BOOT_RECEIPT=0 turns the paper receipt off.
BOOT_RECEIPT = _env_bool("BOOT_RECEIPT", True)


ERROR_TITLE_CAP = 40      # chars of job title echoed in a last_error message
ERROR_DETAIL_CAP = 120    # chars of exception text echoed

_CLIENT = None            # set by __main__ once the paho client exists

# paho 2.x returns an MQTTErrorCode from subscribe(); 1.x returns an int. Both
# compare equal to zero on success, but only 2.x defines the name.
MQTT_ERR_SUCCESS = (getattr(mqtt, "MQTT_ERR_SUCCESS", 0)
                    if mqtt is not None else 0)


def _safe_publish(topic_, payload, retain=True, qos=1):
    """Fire-and-forget publish: paho queues it, we never wait.

    Returns True when the message was queued, False otherwise. Errors are
    logged and swallowed - observability must not take down a worker - but
    the return value lets coalescing callers keep a failed update pending.
    """
    client = _CLIENT
    if client is None:
        return False
    try:
        info = client.publish(topic_, payload, qos=qos, retain=retain)
        rc = getattr(info, "rc", 0)
        if rc in (0, None):
            return True
        if mqtt is not None and rc == mqtt.MQTT_ERR_QUEUE_SIZE:
            print(f"Could not publish to {topic_}: outbound queue full "
                  f"(MAX_QUEUED_MESSAGES={MAX_QUEUED_MESSAGES})")
        else:
            print(f"Could not publish to {topic_}: error {rc}")
    except Exception as e:
        print(f"Could not publish to {topic_}: {e}")
    return False


COUNTER_PUBLISH_INTERVAL = 1.0   # seconds between retained counter updates
_COUNTER_LOCK = threading.Lock()
_COUNTER_STATE = {"client": None, "published_at": 0.0, "dropped": 0,
                  "failed": 0, "dirty": False}


def publish_counters(dropped, failed, force=False):
    """Retained running totals (since process start) for HA sensors.

    A flood of drops would otherwise mean two retained publishes per drop.
    Updates are coalesced to at most one per second per client - the first
    always goes out at once - and the one-second flusher re-publishes the
    latest values, so the sensors still converge on the true totals.
    """
    client = _CLIENT
    now = time.monotonic()
    with _COUNTER_LOCK:
        state = _COUNTER_STATE
        # Totals only ever grow. A stale snapshot from a caller that was
        # scheduled later must not rewind the shared totals (or the retained
        # topic) back to an older value.
        state["dropped"] = max(state["dropped"], dropped)
        state["failed"] = max(state["failed"], failed)
        if (not force and client is state["client"]
                and now - state["published_at"] < COUNTER_PUBLISH_INTERVAL):
            state["dirty"] = True
            return
        # Publish the snapshot, not this caller's arguments: another thread
        # may have stored newer totals already. Holding the lock across the
        # publish keeps an older snapshot from overtaking a newer one.
        dropped, failed = state["dropped"], state["failed"]
        if (_safe_publish(dropped_total_topic, str(dropped))
                and _safe_publish(failed_total_topic, str(failed))):
            state["client"] = client
            state["published_at"] = now
            state["dirty"] = False
        else:
            # The update did not make it to the queue; keep it pending so the
            # flusher retries the newest totals.
            state["dirty"] = True


def flush_counters():
    """Publish counter values held back by the coalescing window, if any."""
    with _COUNTER_LOCK:
        state = _COUNTER_STATE
        if not state["dirty"]:
            return
        dropped, failed = state["dropped"], state["failed"]
        if (_safe_publish(dropped_total_topic, str(dropped))
                and _safe_publish(failed_total_topic, str(failed))):
            state["dirty"] = False
            state["client"] = _CLIENT
            state["published_at"] = time.monotonic()


LAST_ERROR_INTERVAL = 1.0   # seconds between retained last_error updates
COALESCED_FLUSH_INTERVAL = min(COUNTER_PUBLISH_INTERVAL, LAST_ERROR_INTERVAL)
_LAST_ERROR_LOCK = threading.Lock()
_LAST_ERROR_STATE = {"client": None, "published_at": 0.0, "pending": None}


def _coalesce_last_error(payload):
    """Let one last_error update through per interval, holding the newest.

    A flood of drops/rejects would otherwise publish a retained last_error
    for every message. As with the counters, the first update goes out at
    once; later ones inside the window replace each other and are flushed by
    the one-second flusher (or the next update after the window).

    Returns True when the payload was queued. A failed publish is kept
    pending (without advancing published_at) so the next call or flush
    retries it instead of silently dropping the retained error state.
    """
    client = _CLIENT
    now = time.monotonic()
    with _LAST_ERROR_LOCK:
        state = _LAST_ERROR_STATE
        if (client is state["client"]
                and now - state["published_at"] < LAST_ERROR_INTERVAL):
            state["pending"] = payload
            return False
        if _safe_publish(last_error_topic, json.dumps(payload)):
            state["client"] = client
            state["published_at"] = now
            state["pending"] = None
            return True
        state["pending"] = payload
        return False


def flush_last_error():
    """Publish the most recent last_error held back by the coalescing window."""
    with _LAST_ERROR_LOCK:
        state = _LAST_ERROR_STATE
        payload = state["pending"]
        if payload is None:
            return
        if _safe_publish(last_error_topic, json.dumps(payload)):
            state["pending"] = None
            state["client"] = _CLIENT
            state["published_at"] = time.monotonic()


def report_event(kind, label, detail, dropped, failed):
    """Publish a dropped/failed job to MQTT (retained last_error + counters).

    Payload never carries the message body; only the title, cut to
    ERROR_TITLE_CAP chars, and (for failures) a capped exception string.
    """
    try:
        title = (label or "")[:ERROR_TITLE_CAP]
        if kind == "dropped":
            reason = (detail or "queue full")[:ERROR_DETAIL_CAP]
            text = f"{reason}, job {title!r} dropped"
        else:
            text = f"job {title!r} failed: {(detail or '')[:ERROR_DETAIL_CAP]}"
        _coalesce_last_error({
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "kind": kind,
            "message": text,
            "dropped_total": dropped,
            "failed_total": failed,
        })
        publish_counters(dropped, failed)
    except Exception as e:   # never propagate into the worker/network thread
        print(f"Could not report {kind} job: {e}")


PAPER_QUERY_WARN_INTERVAL = 60.0
_PAPER_QUERY_WARN_LOCK = threading.Lock()
_PAPER_QUERY_WARN = {"key": None, "next": 0.0}


def _warn_paper_query_error(device, error):
    """Log a throttled paper-query error for one device/errno pair."""
    now = time.monotonic()
    key = (device, error.errno)
    with _PAPER_QUERY_WARN_LOCK:
        state = _PAPER_QUERY_WARN
        if state["key"] == key and now < state["next"]:
            return
        state["key"] = key
        state["next"] = now + PAPER_QUERY_WARN_INTERVAL
    errno_name = errno.errorcode.get(error.errno, str(error.errno))
    print(f"Paper status query failed for {device}: {errno_name}: {error}")


def query_paper():
    """Ask the printer whether it has paper.

    Returns (present, low) or None when the printer did not answer -
    either it is unidirectional, the device is busy with a print job, or
    it is unplugged. None means "unknown", which is deliberately not the
    same as "out".

    present: False once the paper-end sensor trips.
    low:     True once the near-end sensor trips, on units that have one.
             Always False on units that do not.
    """
    fd = None
    try:
        if not printer_device:
            return None
        try:
            if not stat.S_ISCHR(os.stat(printer_device).st_mode):
                # Not a printer: the documented /tmp smoke-test sink is a
                # regular file. Writing DLE EOT there would overwrite the
                # captured output, and reading the file back would decode its
                # bytes as sensor status and publish invented paper state.
                return None
        except OSError as e:
            if e.errno not in (errno.EBUSY, errno.EAGAIN):
                _warn_paper_query_error(printer_device, e)
            return None
        fd = os.open(printer_device, os.O_RDWR | os.O_NONBLOCK)
        os.write(fd, PAPER_QUERY)
        response = b""
        for _ in range(POLL_ATTEMPTS):
            ready, _, _ = select.select([fd], [], [], POLL_TIMEOUT)
            if not ready:
                continue
            response = os.read(fd, 8)
            if response:
                break
        if not response:
            return None
        status = response[-1]
        # Bits 5 and 6 both set: paper-end sensor reports no paper.
        # Bits 2 and 3 both set: near-end (low paper) sensor has tripped.
        return ((status & 0x60) != 0x60, (status & 0x0C) == 0x0C)
    except OSError as e:
        # EBUSY/EAGAIN are the normal "job or poll holds usblp" answer and
        # stay quiet. ENODEV/ENOENT/EACCES mean the sensor went away or
        # became unreadable; log them (throttled) instead of freezing the
        # retained paper state silently.
        if e.errno not in (errno.EBUSY, errno.EAGAIN):
            _warn_paper_query_error(printer_device, e)
        return None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


# Set once shutdown begins. The availability poller checks it under
# _AVAIL_LOCK before every publish, so it cannot re-publish "online" after
# graceful_shutdown() has published the final "offline".
SHUTDOWN = threading.Event()
# Set by graceful_shutdown() once the retained "offline" has been published
# and the client disconnected. __main__ waits on it before stopping paho's
# network thread so the final availability publish is not cut short.
SHUTDOWN_DONE = threading.Event()
# How long __main__ waits for graceful_shutdown() to finish its final publish
# before it stops paho's network thread regardless.
SHUTDOWN_WAIT = 5.0
_AVAIL_LOCK = threading.Lock()
# Last availability the poller decided on; re-announced on every (re)connect.
LAST_AVAILABILITY = "online"


def printer_device_status(path=None):
    """(online, detail) for the printer device right now.

    Opening is the probe. A missing node (unplugged USB), a permission the
    app user lacks, or a driver that refuses the open all mean "offline".
    EBUSY/EAGAIN means the node is there but held (a print job, or our own
    paper poll), so that counts as online - reporting "offline" for the
    length of every receipt would flap availability.

    Nothing is written, so a regular-file PRINTER_DEVICE (the smoke-test
    path) is left untouched apart from the open/close.
    """
    path = printer_device if path is None else path
    if not path:
        return False, "no PRINTER_DEVICE configured"
    try:
        fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
    except OSError as e:
        if e.errno in (errno.EBUSY, errno.EAGAIN):
            return True, f"{path} is busy (in use)"
        if e.errno not in (errno.ENOENT, errno.ENODEV, errno.ENXIO):
            # EACCES is included on purpose: a permissions problem is
            # actionable and the README promises this line for it. Only a
            # missing node stays quiet, because an unplugged printer is a
            # normal state the panel already reports.
            print(f"Printer device check failed for {path}: {e}")
        return False, f"{path}: {e.strerror or e}"
    else:
        os.close(fd)
        return True, f"{path} open OK"


def probe_printer_device(path=None):
    """True when printer_device_status() says the device is usable."""
    return printer_device_status(path)[0]


_RUNTIME_STATUS_WARN_LOCK = threading.Lock()
_RUNTIME_STATUS_WARNED = set()


def write_runtime_status(availability=None, subscription_ok=None,
                         device_online=None):
    """Best-effort live state for the panel's /status; never raises.

    The panel runs in its own process, so it cannot see this module's
    globals. It reads this small JSON file instead (see
    settings_store.runtime_status_path()). A missing, unreadable, corrupt or
    stale file is handled by the panel, so a failure here is only logged.
    """
    directory = os.path.dirname(settings_store.runtime_status_path()) or "."
    if not os.path.isdir(directory):
        # Panel and handler both need the data volume. The docstring promises
        # failures are logged; returning silently hid a missing mount.
        with _RUNTIME_STATUS_WARN_LOCK:
            first = directory not in _RUNTIME_STATUS_WARNED
            _RUNTIME_STATUS_WARNED.add(directory)
        if first:
            print(f"Cannot write runtime status: directory {directory} "
                  f"does not exist")
        return
    path = settings_store.runtime_status_path()
    data = {"updated": time.time()}
    if availability is not None:
        data["availability"] = str(availability)
    if subscription_ok is not None:
        data["subscription_ok"] = bool(subscription_ok)
    if device_online is not None:
        data["device_online"] = bool(device_online)
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(prefix=".handler-status-", dir=directory,
                                   text=True)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, sort_keys=True)
            fh.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception as e:
        print(f"Could not write runtime status {path}: {e}")
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def current_availability(client):
    """"online" or "offline" for the printer right now.

    A lost broker link or a refused command subscription outranks the device
    probe: no job can arrive and nothing published now reaches the broker, so
    reporting the device's own health would be a lie. Shared by the poller and
    the (re)subscribe path so a reconnect never re-announces a stale state.
    """
    if not _client_is_connected(client):
        return "offline"
    if SUBSCRIPTION_REFUSED:
        return "offline"
    return "online" if probe_printer_device() else "offline"


def publish_availability(client, interval=60):
    """Publish printer availability periodically.

    Availability is the device probe alone: CUPS is not part of the image or
    the data path (the ESC/POS bytes go straight to PRINTER_DEVICE), so
    lpstat would only add a dependency that can disagree with reality.
    """
    def check_printer():
        """"online" or "offline" from the printer device itself."""
        return current_availability(client)

    def poll_once(state):
        global LAST_AVAILABILITY
        connected = _client_is_connected(client)
        status = check_printer()

        # Only log on change; the availability topic is published on every poll
        # LAST_AVAILABILITY is what _on_subscribed() re-announces after a
        # reconnect, so a poll during an outage must not replace it.
        if connected:
            LAST_AVAILABILITY = status
        write_runtime_status(
            availability=status,
            subscription_ok=connected and not SUBSCRIPTION_REFUSED,
            device_online=probe_printer_device())
        if status != state["status"]:
            print(f"Publishing status: {status}")
            state["status"] = status
        with _AVAIL_LOCK:
            if SHUTDOWN.is_set():
                return False
            if connected:
                client.publish(availability_topic, str(status), qos=1,
                               retain=True)
        if not connected:
            # Leave the paper state alone while the broker is away: nothing
            # published now is delivered, and the first connected poll must
            # re-read it instead of keeping a stale retained value.
            return True

        # Paper sensor. Polled on the same cadence so only one thread
        # ever touches the device. An unanswered query leaves the last
        # known value retained rather than reporting a false "out".
        # Hold the same lock as the settings swap so the device, topic names
        # and published paper state always belong to the same configuration.
        with _AVAIL_LOCK:
            result = query_paper()
            if result is None:
                if not state["warned_no_sensor"] and state["paper"] is None:
                    print(f"No paper status from {printer_device} "
                          "(printer may be unidirectional)")
                    state["warned_no_sensor"] = True
                elif (state["paper"] is not None
                      and not state["warned_unavailable"]):
                    was = "ON" if state["paper"] else "OFF"
                    print(f"Paper status unavailable from {printer_device} "
                          f"(was {was}; keeping last known state)")
                    state["warned_unavailable"] = True
            else:
                state["warned_unavailable"] = False
                paper, low = result

                payload = "ON" if paper else "OFF"
                if paper != state["paper"]:
                    print(f"Publishing paper: {payload}")
                    state["paper"] = paper
                client.publish(paper_topic, payload, qos=1, retain=True)

                low_payload = "ON" if low else "OFF"
                if low != state["low"]:
                    print(f"Publishing paper_low: {low_payload}")
                    state["low"] = low
                client.publish(paper_low_topic, low_payload, qos=1, retain=True)
        # The counters and last_error are coalesced to one publish per
        # second; an event burst that ended inside that window is flushed on
        # this cadence too.
        flush_counters()
        flush_last_error()
        return True

    def publish_status():
        state = {"status": None, "paper": None, "low": None,
                 "warned_no_sensor": False, "warned_unavailable": False}
        while True:
            try:
                if not poll_once(state):
                    return
            except Exception as e:   # a bad publish must not end the poller
                print(f"Availability poll failed: {e}")
            # Sleep until the next poll, but wake every second (or sooner on
            # shutdown) to flush coalesced counters/last_error: a 60 s poll
            # interval must not delay a 1 s coalescing window by a minute.
            deadline = time.monotonic() + interval
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                if SHUTDOWN.wait(min(left, COALESCED_FLUSH_INTERVAL)):
                    return
                if _CLIENT is None or not _client_is_connected(client):
                    continue
                try:
                    flush_counters()
                    flush_last_error()
                except Exception as e:
                    print(f"Availability poll failed: {e}")

    thread = threading.Thread(target=publish_status, daemon=True)
    thread.start()
    return thread


AVAILABILITY_THREAD = None

# The broker refused the command topic subscription (ACL). No print job can
# arrive, so the availability poller must not advertise the device as online.
SUBSCRIPTION_REFUSED = False
# mid of the SUBSCRIBE awaiting its SUBACK. Callbacks are reused across
# reconnects, so only a SUBACK for this mid may mark the connection live.
_PENDING_SUBSCRIBE_MID = None
# A denied SUBACK does not make paho reconnect, and fixing the broker ACL
# does not resend it, so retry the subscription on the live connection.
SUBSCRIBE_RETRY_INTERVAL = 30.0
SUBSCRIPTION_RETRY_THREAD = None
# The boot receipt is once per process, and only after a granted SUBACK: a
# refused broker login or denied subscription must not queue a receipt.
ANNOUNCED = False


def graceful_shutdown(client, publish_timeout=2):
    """Announce offline, then disconnect.

    A clean DISCONNECT makes the broker discard the will, which would leave
    the retained availability stuck at "online"; so publish "offline"
    ourselves first (qos 1, retained) and wait briefly for the ack. The
    paper topics are left as they are. Runs on a helper thread, never in
    the signal handler.
    """
    with _AVAIL_LOCK:
        SHUTDOWN.set()
    try:
        info = client.publish(availability_topic, "offline", qos=1, retain=True)
        info.wait_for_publish(publish_timeout)
    except Exception as e:
        print(f"Could not publish offline before disconnect: {e}")
    write_runtime_status(availability="offline", subscription_ok=False)
    # Stops this connection's network loop (loop_forever() or the thread
    # started by loop_start()); disconnect also suppresses reconnect.
    try:
        client.disconnect()
    finally:
        SHUTDOWN_DONE.set()


CONNECT_BACKOFF_START = 1.0
CONNECT_BACKOFF_MAX = 30.0
RECONNECT_POLL = 0.5       # seconds between reload checks while backing off


def apply_connection_settings(client):
    """Re-apply login, TLS and the last will from the current settings.

    paho reads them when it builds the CONNECT packet, so this must run
    before every connect attempt: a broker or login change saved from the
    panel is otherwise only used by the next container start.
    """
    if username and password:
        client.username_pw_set(username, password)
    else:
        client.username_pw_set(None)
    configure_tls(client)
    client.will_set(availability_topic, "offline", qos=1, retain=True)


def current_broker():
    """(host, port) to dial now; the port is re-read from the environment."""
    global broker_port
    broker_port = _broker_port()
    return broker, broker_port


def connect_with_retry(client, host, port, keepalive=60, stop=None, sleep=None,
                       reload_event=None, target=None, prepare=None):
    """client.connect() until it works, with doubling backoff (capped).

    `target` (optional) returns the (host, port) to dial and is called before
    every attempt, so a broker changed from the panel is picked up without a
    restart; `prepare` (optional) re-applies login/TLS/will first. When
    `reload_event` is set - on the next attempt or during a backoff wait -
    this returns False at once and the caller re-reads the settings and
    calls it again.

    Returns True once connected, False if shutdown was requested or a reload
    interrupted the wait.
    """
    stop = SHUTDOWN if stop is None else stop
    wait = stop.wait if sleep is None else sleep
    delay = CONNECT_BACKOFF_START
    while not stop.is_set():
        if reload_event is not None and reload_event.is_set():
            return False
        host_, port_ = (target() if target is not None else (host, port))
        if prepare is not None:
            try:
                prepare()
            except Exception as e:
                print(f"Could not apply the new connection settings yet: {e}")
        try:
            client.connect(host_, port_, keepalive)
        except Exception as e:
            print(f"Cannot reach MQTT broker {host_}:{port_}: {e}; "
                  f"retrying in {delay:g}s")
            if sleep is not None:
                wait(delay)
            elif reload_event is None:
                wait(delay)
            else:
                # Sleep in slices: a 30 s backoff must not delay a panel
                # change (or SIGTERM) by more than RECONNECT_POLL seconds.
                deadline = time.monotonic() + delay
                while not stop.is_set() and not reload_event.is_set():
                    left = deadline - time.monotonic()
                    if left <= 0:
                        break
                    stop.wait(min(RECONNECT_POLL, left))
            delay = min(delay * 2, CONNECT_BACKOFF_MAX)
            continue
        # connect() can return after a stop or settings change landed while
        # the CONNACK was in flight. Reporting success here would make the
        # caller enter the network loop for a connection it is about to drop.
        if stop.is_set() or (reload_event is not None
                             and reload_event.is_set()):
            try:
                client.disconnect()
            except Exception as e:
                print(f"Could not disconnect after a late stop: {e}")
            return False
        return True
    return False


def startup_warnings(user=None, pw=None, env=None):
    """Plain-language warnings about an open MQTT setup (printed at start)."""
    env = os.environ if env is None else env
    user = username if user is None else user
    pw = password if pw is None else pw
    warnings = []
    if not (user and pw):
        warnings.append(
            "WARNING: connecting to the MQTT broker without a username and "
            "password. Anyone who can publish to the command topic can print. "
            "Set MQTT_USERNAME and MQTT_PASSWORD and limit who may publish "
            f"to '{topic}' in the broker.")
    elif user == "your-username":
        warnings.append(
            "WARNING: MQTT_USERNAME is still the placeholder 'your-username'.")
    if (not _env_bool("MQTT_TLS", False, env)
            and broker not in ("localhost", "127.0.0.1", "::1")):
        warnings.append(
            "WARNING: MQTT_TLS is off, so the broker login and every print "
            "job cross the network unencrypted. Turn on MQTT_TLS if the "
            "broker is not on this machine.")
    return warnings


def install_term_handler(client):
    """SIGTERM -> set an Event; a helper thread does the real work.

    The handler runs on the main thread, which is inside loop_forever();
    calling client.publish/disconnect from it can deadlock on paho's
    out-packet mutex, so it only sets the Event.
    """
    stop = threading.Event()

    def _watch():
        stop.wait()
        graceful_shutdown(client)

    threading.Thread(target=_watch, name="shutdown", daemon=True).start()
    signal.signal(signal.SIGTERM, lambda signum, frame: stop.set())
    return stop


def start_settings_watcher(client, reload_event, interval=2.0):
    """Apply panel changes without restarting the container.

    Paper width and printer device take effect on the next job. A broker or
    login change disconnects the client so the main loop reconnects with the
    new values; the same client object is reused, so the availability poller
    and its retained topic keep working.
    """
    def _loop():
        seen = settings_store.fingerprint()
        while not SHUTDOWN.wait(interval):
            current = settings_store.fingerprint()
            if current == seen:
                continue
            seen = current
            try:
                changed = apply_runtime_settings(client=client)
            except Exception as e:
                print(f"Ignoring settings change: {e}")
                continue
            if not changed:
                continue
            print(f"Settings changed: {', '.join(changed)}")
            if any(key in changed for key in RECONNECT_KEYS):
                reload_event.set()
                try:
                    client.disconnect()
                except Exception as e:
                    print(f"Could not reconnect for new settings yet: {e}")

    thread = threading.Thread(target=_loop, name="settings", daemon=True)
    thread.start()
    return thread


def on_connect(client, userdata, flags, rc):
    """Callback for when the client connects to the MQTT broker.

    A successful CONNACK only means the broker accepted the connection. The
    handler cannot receive a single print job until the broker also grants
    the command subscription, which an ACL can refuse. Everything that
    reports the device as connected/online therefore waits for the SUBACK.
    """
    global _PENDING_SUBSCRIBE_MID
    if rc != 0:
        reason = (mqtt.connack_string(rc) if mqtt is not None
                  else "unknown reason")
        print(f"Failed to connect, return code {rc} ({reason})")
        return
    # QoS 1 subscription: paho delivers retained/queued messages at the
    # subscription QoS, so a QoS 0 default would drop HA's qos-2 publishes
    # that arrive while the container is disconnected. Clean session
    # still loses genuine broker-offline messages - that is inherent.
    try:
        result, mid = client.subscribe(topic, qos=1)
    except Exception as e:
        _PENDING_SUBSCRIBE_MID = None
        _subscription_refused(client, f"subscribe failed: {e}")
        return
    if result != MQTT_ERR_SUCCESS:
        _PENDING_SUBSCRIBE_MID = None
        _subscription_refused(client, f"subscribe returned error {result}")
        return
    _PENDING_SUBSCRIBE_MID = mid


def on_subscribe(client, userdata, mid, granted_qos):
    """Handle SUBACK; only a granted subscription makes the handler live.

    Without this check an ACL that denies the command topic still produced
    "Connected to MQTT broker!" and a retained "online", while the broker
    dropped every job. paho only logs SUBACK at DEBUG, so nothing else saw it.
    """
    global _PENDING_SUBSCRIBE_MID
    if _PENDING_SUBSCRIBE_MID is None or mid != _PENDING_SUBSCRIBE_MID:
        return          # stale SUBACK from a previous connection
    _PENDING_SUBSCRIBE_MID = None
    codes = tuple(granted_qos or ())
    # MQTT failure code 0x80: the broker refused the subscription.
    if not codes or any(int(code) & 0x80 for code in codes):
        _subscription_refused(client, f"SUBACK {list(codes)}")
        return
    _on_subscribed(client)


def on_disconnect(client, userdata, rc):
    """paho reports a lost broker connection.

    The availability poller only runs every 60s, so without this the panel's
    runtime status could keep claiming mqtt_online/subscription_ok for up to
    a minute after the broker went away. LAST_AVAILABILITY is left alone: it
    is what _on_subscribed() re-announces after paho's automatic reconnect.
    """
    write_runtime_status(availability="offline", subscription_ok=False,
                         device_online=probe_printer_device())
    if rc != 0:
        print(f"Disconnected from MQTT broker (rc={rc}); reconnecting")


def _subscription_refused(client, detail):
    """Report a refused/denied command subscription and stay offline."""
    global SUBSCRIPTION_REFUSED, LAST_AVAILABILITY
    SUBSCRIPTION_REFUSED = True
    LAST_AVAILABILITY = "offline"
    print(f"ERROR: the broker refused the subscription to {topic}: {detail}. "
          "Printing is disabled until the broker ACL allows it; retrying "
          f"every {SUBSCRIBE_RETRY_INTERVAL:g}s. See "
          "docs/mqtt-broker-acls.md.")
    try:
        client.publish(availability_topic, "offline", qos=1, retain=True)
    except Exception as e:
        print(f"Could not publish offline state: {e}")
    write_runtime_status(availability="offline", subscription_ok=False,
                         device_online=probe_printer_device())
    _start_subscription_retry(client)


def _client_is_connected(client):
    """paho's connection state; fakes without is_connected() count as up."""
    is_connected = getattr(client, "is_connected", None)
    if not callable(is_connected):
        return True
    try:
        return bool(is_connected())
    except Exception:
        return False


def _subscription_retry(client):
    """One resubscribe attempt for a refused command topic.

    True means paho accepted the SUBSCRIBE; on_subscribe() handles the SUBACK
    and clears SUBSCRIPTION_REFUSED when the broker grants it.
    """
    global _PENDING_SUBSCRIBE_MID
    if _PENDING_SUBSCRIBE_MID is not None:
        return False            # an earlier SUBSCRIBE is still awaiting SUBACK
    if not _client_is_connected(client):
        return False            # on_connect() resubscribes after a reconnect
    try:
        result, mid = client.subscribe(topic, qos=1)
    except Exception as e:
        print(f"Could not retry the subscription to {topic}: {e}")
        return False
    if result != MQTT_ERR_SUCCESS:
        return False
    _PENDING_SUBSCRIBE_MID = mid
    return True


def _start_subscription_retry(client, interval=None):
    """Retry a refused command subscription while the connection stays up.

    A reconnect already calls on_connect(), which subscribes again, so this
    only covers the connected-but-denied case. It stops on the first grant,
    or when the connection drops (on_connect resubscribes on reconnect).
    """
    global SUBSCRIPTION_RETRY_THREAD
    if (SUBSCRIPTION_RETRY_THREAD is not None
            and SUBSCRIPTION_RETRY_THREAD.is_alive()):
        return SUBSCRIPTION_RETRY_THREAD
    interval = SUBSCRIBE_RETRY_INTERVAL if interval is None else interval

    def _loop():
        while not SHUTDOWN.wait(interval):
            if not SUBSCRIPTION_REFUSED:
                return
            if not _client_is_connected(client):
                return
            _subscription_retry(client)

    thread = threading.Thread(target=_loop, name="subscription-retry",
                              daemon=True)
    thread.start()
    SUBSCRIPTION_RETRY_THREAD = thread
    return thread


def _on_subscribed(client):
    """Per-connect work that is only safe once the subscription is granted."""
    global AVAILABILITY_THREAD, SUBSCRIPTION_REFUSED, ANNOUNCED
    global LAST_AVAILABILITY
    SUBSCRIPTION_REFUSED = False
    # Recompute instead of re-announcing LAST_AVAILABILITY: that global still
    # says "offline" from a refused subscription (or a broker outage), and the
    # subscription was just granted, so republishing it would leave a stale
    # retained "offline" until the next 60s poll.
    status = current_availability(client)
    LAST_AVAILABILITY = status
    write_runtime_status(availability=status, subscription_ok=True,
                         device_online=probe_printer_device())
    print("Connected to MQTT broker!")
    # Retained discovery configs: published on every connect so a broker
    # that lost them (or a renamed topic) still ends up with the right
    # entities in Home Assistant.
    if HA_DISCOVERY:
        for config_topic, config in discovery_messages():
            client.publish(config_topic, json.dumps(config), qos=1,
                           retain=True)
    # Overwrite a retained "offline" (our will, or the broker's after a
    # drop) now rather than at the next 60s poll.
    with _AVAIL_LOCK:
        if not SHUTDOWN.is_set():
            client.publish(availability_topic, LAST_AVAILABILITY,
                           qos=1, retain=True)
    # Make the retained counters exist (0) so HA sensors resolve at once;
    # force past the coalescing window so a reconnect always republishes.
    worker = get_worker()
    publish_counters(worker.dropped, worker.failed, force=True)
    flush_last_error()
    # Start publishing availability - ONCE. paho calls on_connect again
    # on every auto-reconnect; spawning the thread here would accumulate
    # duplicate 60s pollers per outage (and multiply device openers).
    if AVAILABILITY_THREAD is None or not AVAILABILITY_THREAD.is_alive():
        AVAILABILITY_THREAD = publish_availability(client)
    # The boot receipt must not claim success for a refused broker login or
    # a denied subscription, and it is once per process, not per connect.
    if not ANNOUNCED:
        ANNOUNCED = True
        announce_online()



INTAKE_LOG_INTERVAL = 1.0   # seconds between per-message intake log lines
_INTAKE_LOG_LOCK = threading.Lock()
_INTAKE_LOG_STATE = {"next": 0.0, "suppressed": 0}


def _topic_for_log(topic):
    """Topic text safe for one log line; control characters are escaped."""
    text = str(topic)
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        return repr(text)
    return text


def log_intake(message):
    """Print at most one per-message intake line per interval.

    on_message runs on paho's network thread, so an unauthenticated flood of
    malformed, oversized, retained or rate-limited messages would otherwise
    write one line each and let the container's stdout grow without bound.
    The first line in a window is printed; later ones are counted and folded
    into the next printed line.
    """
    now = time.monotonic()
    with _INTAKE_LOG_LOCK:
        state = _INTAKE_LOG_STATE
        if now < state["next"]:
            state["suppressed"] += 1
            return
        suppressed, state["suppressed"] = state["suppressed"], 0
        state["next"] = now + INTAKE_LOG_INTERVAL
    if suppressed:
        print(f"{message} ({suppressed} more suppressed)")
    else:
        print(message)


def reset_intake_log():
    """Clear the intake log throttle (tests start each case at line one)."""
    with _INTAKE_LOG_LOCK:
        _INTAKE_LOG_STATE["next"] = 0.0
        _INTAKE_LOG_STATE["suppressed"] = 0


class PrintWorker:
    """Runs print jobs one at a time, in arrival order, off the network thread.

    paho runs on_message on its network thread; gs and the device write
    can take many seconds there and would stall keepalives and every other
    message. Callbacks only enqueue; this single daemon thread does the work.
    """

    _STOP = object()   # sentinel: wakes a blocked worker on shutdown

    def __init__(self, maxsize, reporter=None, max_per_minute=0):
        self._reporter = reporter   # (kind, label, detail, dropped, failed)
        self._max_per_minute = max_per_minute   # 0 = no limit
        self._accepted = collections.deque()    # monotonic times of accepted jobs
        self._queue = queue.Queue(maxsize=maxsize)
        self._stop = threading.Event()
        self._thread = None
        self._lock = threading.Lock()
        self.dropped = 0
        self.failed = 0

    def _report(self, kind, label, detail):
        if self._reporter is None:
            return
        try:
            with self._lock:
                dropped, failed = self.dropped, self.failed
            self._reporter(kind, label, detail, dropped, failed)
        except Exception as e:
            print(f"Error reporting {kind} job: {e}")

    def start(self):
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._stop.clear()
                self._thread = threading.Thread(
                    target=self._run, name="print-worker", daemon=True)
                self._thread.start()

    def submit(self, job, label=""):
        """Queue job (a zero-arg callable); False if dropped because full.

        label (the job title) is only used in drop/failure reports.

        Never blocks. Starts the worker on first use.
        """
        self.start()
        token = self._rate_check()
        if token is False:
            with self._lock:
                self.dropped += 1
                total = self.dropped
            log_intake(f"WARNING: more than {self._max_per_minute} jobs in a "
                       f"minute; dropped newest message "
                       f"({total} dropped since start)")
            self._report("dropped", label, "rate limit")
            return False
        try:
            self._queue.put_nowait(job)
            return True
        except queue.Full:
            # The job never queued, so give its rate-limit slot back: a full
            # queue must not consume the next minute's budget.
            self._rate_rollback(token)
            with self._lock:
                self.dropped += 1
                total = self.dropped
            log_intake(f"WARNING: print queue full "
                       f"({self._queue.maxsize} waiting); dropped newest "
                       f"message ({total} dropped since start)")
            self._report("dropped", label, "")
            return False

    def _rate_check(self):
        """Take a slot in the one-minute window; returns a rollback token.

        False means the limit rejected the job, None means no limit applies,
        else the token is the recorded timestamp, for _rate_rollback() when
        queueing the job fails.
        """
        if self._max_per_minute <= 0:
            return None
        now = time.monotonic()
        with self._lock:
            while self._accepted and now - self._accepted[0] > 60:
                self._accepted.popleft()
            if len(self._accepted) >= self._max_per_minute:
                return False
            self._accepted.append(now)
            return now

    def _rate_rollback(self, token):
        """Give back the slot taken by _rate_check when the queue was full."""
        if token is None:
            return
        with self._lock:
            try:
                self._accepted.remove(token)
            except ValueError:
                pass

    def _rate_ok(self):
        """Sliding one-minute window; records the job when it is accepted."""
        return self._rate_check() is not False

    def reject(self, label, detail):
        """Count and publish a message that was refused before queueing."""
        with self._lock:
            self.failed += 1
        self._report("failed", label, detail)

    def _run(self):
        while not self._stop.is_set():
            job = self._queue.get()
            try:
                if job is self._STOP or self._stop.is_set():
                    return
                try:
                    job()
                except Exception as e:   # one bad job must not kill the worker
                    label = getattr(job, "label", "")
                    print(f"Error printing job {label!r}: "
                          f"{type(e).__name__}: {e}")
                    with self._lock:
                        self.failed += 1
                    self._report("failed", label,
                                 f"{type(e).__name__}: {e}")
            finally:
                self._queue.task_done()

    def flush(self):
        """Block until every queued job has finished (tests/diagnostics)."""
        self._queue.join()

    def stop(self, timeout=SHUTDOWN_JOIN_TIMEOUT):
        """Stop after the job in flight; queued jobs are discarded.

        Returns True if the thread exited within timeout.
        """
        self._stop.set()
        thread = self._thread
        if thread is None:
            return True
        discarded = 0
        try:   # make room for the sentinel by discarding waiting jobs
            while True:
                self._queue.get_nowait()
                self._queue.task_done()
                discarded += 1
        except queue.Empty:
            pass
        if discarded:
            print(f"Shutdown: discarded {discarded} queued print job(s)")
        try:
            self._queue.put_nowait(self._STOP)
        except queue.Full:
            pass
        thread.join(timeout)
        if thread.is_alive():
            print(f"Print worker still busy after {timeout}s; exiting anyway")
            return False
        return True


_WORKER = None
_WORKER_LOCK = threading.Lock()


def get_worker():
    global _WORKER
    with _WORKER_LOCK:
        if _WORKER is None:
            _WORKER = PrintWorker(PRINT_QUEUE_SIZE, reporter=report_event,
                                 max_per_minute=MAX_JOBS_PER_MINUTE)
        return _WORKER


def flush_jobs():
    get_worker().flush()


def shutdown_worker(timeout=SHUTDOWN_JOIN_TIMEOUT):
    global _WORKER
    with _WORKER_LOCK:
        worker, _WORKER = _WORKER, None
    return worker.stop(timeout) if worker else True


MAX_TITLE_CHARS = 200
MAX_MESSAGE_CHARS = 65536    # MQTT intake cap: one line ≈ 19pt of page
# Refuse anything this large before decoding it: MAX_MESSAGE_CHARS plus the
# JSON envelope is far below 1 MiB, and decode/json.loads must not run for a
# payload the app would truncate anyway.
MAX_PAYLOAD_BYTES = 1024 * 1024

def on_message(client, userdata, msg):
    """Callback for when a message is received."""
    # errors="ignore": replace would turn one bad byte into U+FFFD, which
    # reportlab's WinAnsi fonts cannot encode - the whole receipt would be
    # silently dropped. Dropping bad bytes keeps the rest printable.
    # A retained command would reprint on every reconnect/restart; commands
    # are events, so ignore broker-replayed retained ones.
    # paho 2.x sets a bool, paho 1.x (what the Alpine image ships) an int
    # 0/1, so this must be a truth test: `is True` would let a retained
    # command reprint on every reconnect/restart.
    topic_text = _topic_for_log(msg.topic)
    if getattr(msg, "retain", False):
        log_intake(f"Ignoring retained message on topic {topic_text}")
        return
    payload_bytes = getattr(msg, "payload", b"") or b""
    if len(payload_bytes) > MAX_PAYLOAD_BYTES:
        # Reject before decode/json.loads and before any topic/text derived
        # from the payload is published; only the generic counters report it.
        get_worker().reject("", f"payload exceeds {MAX_PAYLOAD_BYTES} bytes")
        log_intake(f"Ignoring {len(payload_bytes)}-byte message on topic "
                   f"{topic_text} (limit {MAX_PAYLOAD_BYTES})")
        return
    payload_text = payload_bytes.decode(errors="ignore")
    try:
        payload = json.loads(payload_text)
    except json.JSONDecodeError as e:
        log_intake(f"Error decoding JSON: {e}")
        get_worker().reject("", "message is not valid JSON")
        return
    if not isinstance(payload, dict):
        log_intake("Error handling message: Payload is not a JSON object")
        get_worker().reject("", "message is not a JSON object")
        return
    try:
        printer_name = payload.get("printer_name")
        # Coerce: JSON can carry numbers/lists/null here, which would fail
        # later on the worker thread. Newlines would draw as one long line.
        # An explicit JSON null is not the string "None": use the defaults.
        raw_title = payload.get("title")
        title = ("" if raw_title is None
                 else " ".join(str(raw_title).split()))
        title = title[:MAX_TITLE_CHARS] or "Print Job"
        raw_message = payload.get("message")
        message = "No message provided" if raw_message is None else str(raw_message)
        if not message:
            message = "No message provided"

        if not printer_name:
            get_worker().reject(title, "missing printer_name")
            log_intake("Error handling message: Missing 'printer_name' in "
                       "payload")
            return

        # Cap intake: page height and gs raster memory scale with the
        # message; a 64KB message already means a several-meter receipt.
        if len(message) > MAX_MESSAGE_CHARS:
            message = message[:MAX_MESSAGE_CHARS]
            log_intake(f"Message truncated to {MAX_MESSAGE_CHARS} chars")

        # PDF -> pbmraw raster -> ESC/POS -> printer device (direct write;
        # EBUSY retries while the paper poll holds the device). Runs on the
        # print worker thread, not paho's network thread; print_job is
        # looked up at run time.
        job = lambda: print_job(title, message)
        job.label = title   # only echoed (capped) in drop/failure reports
        if get_worker().submit(job, label=title):
            # Log acceptance, not arrival: a refused message already has its
            # throttled drop/reject line, and a flood must not log per message.
            log_intake(f"Received message on topic {topic_text}")

    except Exception as e:
        log_intake(f"Error handling message: {type(e).__name__}: {e}")
        get_worker().reject("", f"internal error: {type(e).__name__}: {e}")


def break_word(word, max_width, font="Helvetica", size=10):
    """Split one unbreakable word into chunks that each fit max_width.

    Always makes progress (at least one character per chunk) so a glyph
    wider than the line cannot loop forever.
    """
    chunks = []
    chunk = ""
    width = 0.0
    for ch in word:
        ch_width = pdfmetrics.stringWidth(ch, font, size)
        if chunk and width + ch_width > max_width:
            chunks.append(chunk)
            chunk = ch
            width = ch_width
        else:
            chunk += ch
            width += ch_width
    if chunk:
        chunks.append(chunk)
    return chunks


def fit_title(title, max_width, font="Helvetica-Bold", size=12):
    """Title cut to max_width points, with a trailing ellipsis if it does not fit.

    drawString does not clip, and the raster is exactly the page width, so a
    long title would run off the paper (and past the printable head).
    """
    if pdfmetrics.stringWidth(title, font, size) <= max_width:
        return title
    ellipsis = "..."
    if pdfmetrics.stringWidth(ellipsis, font, size) > max_width:
        return ""
    low, high = 0, len(title)
    while low < high:
        middle = (low + high + 1) // 2
        if pdfmetrics.stringWidth(title[:middle] + ellipsis, font, size) <= max_width:
            low = middle
        else:
            high = middle - 1
    return title[:low].rstrip() + ellipsis


def generate_pdf(title, message, pdf_path, profile=None):
    """Generate a PDF optimized for thermal receipt printers.

    profile is the paper profile snapshotted for this job (see print_job);
    omitting it reads the active profile once. Passing one keeps the PDF
    layout and the ESC/POS raster on the same paper even if the panel saves
    a new width while the job is running.
    """
    # Lay the page out to the printable area, not the roll width: 48 mm paper
    # gives 384 px, a "58 mm" roll also gives 384 px (48 mm printable) and an
    # 80 mm roll gives 576 px (72 mm printable) at 203 dpi. Using the roll
    # width here would push the right margin past the raster and clip it.
    if profile is None:
        profile = escpos.current_paper_profile()
    page_width = profile.print_area_mm * mm
    margin = 5 * mm  # Margins for the receipt
    content_width = page_width - (2 * margin)

    # Nothing below the raster cap is ever printed, so stop wrapping as soon
    # as the cap is reached: a huge message must not make a huge PDF (or a
    # 64 KB wrap pass) for ghostscript to chew on.
    line_height = 12  # Line height in points
    max_lines = int(RASTER_HEIGHT_PX * 72 / RASTER_DPI_Y / line_height) + 4

    # Split message into wrapped lines based on content width. reportlab's
    # simpleSplit does the greedy word wrap; a chunk that is still wider
    # than the line (one unbreakable word) is hard-broken with break_word.
    lines = []
    for part in message.split('\n'):
        if len(lines) >= max_lines:
            break
        if not part.strip():
            lines.append("")   # keep blank lines as real vertical gaps
            continue
        for line in simpleSplit(part.strip(), "Helvetica", 10, content_width):
            if len(lines) >= max_lines:
                break
            if pdfmetrics.stringWidth(line, "Helvetica", 10) <= content_width:
                lines.append(line)
            else:
                for chunk in break_word(line, content_width):
                    if len(lines) >= max_lines:
                        break
                    lines.append(chunk)
    if len(lines) > max_lines:
        lines = lines[:max_lines]

    # The page must never be taller than the raster. With -dFIXEDMEDIA and
    # an oversized page, ghostscript anchors the receipt at the BOTTOM and
    # clips the TOP: the title and first message lines disappear. Keep those
    # and drop message lines that would not fit above the bottom margin.
    # The -4 leaves room for the +4 safety lines pdf_to_escpos adds.
    raster_max_height = max(0, RASTER_HEIGHT_PX - 4) * 72 / RASTER_DPI_Y

    # Calculate the required height for the content
    calculated_height = margin + (len(lines) + 2) * line_height  # Extra lines for title and footer

    # Ensure the page height is always greater than the width for portrait orientation
    page_height = max(calculated_height, page_width + 1)
    if page_height > raster_max_height:
        page_height = raster_max_height
        # Title, divider, first message line and the bottom divider take
        # 3 line heights; the rest is message text.
        fit_lines = max(
            0, int((page_height - 2 * margin) // line_height) - 3)
        if len(lines) > fit_lines:
            dropped = len(lines) - fit_lines
            lines = lines[:fit_lines]
            print(f"Receipt is too long for RASTER_HEIGHT_PX="
                  f"{RASTER_HEIGHT_PX}; dropping the last {dropped} message "
                  f"line(s) from the bottom")

    c = canvas.Canvas(pdf_path, pagesize=(page_width, page_height))

    # We need to start drawing from the top of the page
    y = page_height - margin

    # Title Section
    c.setFont("Helvetica-Bold", 12)
    fitted_title = fit_title(title, content_width)
    if fitted_title != title:
        print(f"Title truncated to fit the printable width: {fitted_title!r}")
    c.drawString(margin, y, fitted_title)

    # Divider
    y -= line_height
    c.line(margin, y, page_width - margin, y)

    # Message Section
    y -= line_height
    c.setFont("Helvetica", 10)
    for line in lines:
        c.drawString(margin, y, line)
        y -= line_height

    # Divider
    y -= line_height
    c.line(margin, y, page_width - margin, y)

    c.save()
    print(f"PDF saved to {pdf_path}")
    return page_height


def pdf_to_escpos(pdf_path, settings, page_height_pt=None, profile=None,
                  width_px=None):
    """Rasterize a PDF with ghostscript pbmraw and encode it as ESC/POS.

    pbmraw emits packed 1 bpp rows, black = 1 - the same bit order and
    polarity as both CUPS raster and ESC/POS GS v 0 raster data.

    page_height_pt is the page height in points from generate_pdf(); the
    -g raster height is sized from it because -dFIXEDMEDIA pins the device
    to -g and would silently clip any receipt taller than the fixed
    1600-line (200 mm) default. Falls back to RASTER_HEIGHT_PX when unset
    (e.g. scripts/smoke_test.sh calls this with two arguments).

    profile and width_px are the per-job paper snapshot (see print_job); when
    omitted the active profile and the configured RASTER_WIDTH_PX are read
    once. The same snapshot must be used for the PDF and this stage.
    """
    if profile is None:
        profile = escpos.current_paper_profile()
    if width_px is None:
        width_px = _raster_width(profile)
    height_px = RASTER_HEIGHT_PX
    if page_height_pt is not None:
        height_px = (int(page_height_pt) * RASTER_DPI_Y) // 72 + 4
        if height_px > RASTER_HEIGHT_PX:
            # ghostscript pins the raster to the bottom of the page, so an
            # oversized page loses its top (title and first lines), not its
            # bottom. generate_pdf sizes pages to fit; this is a backstop
            # for direct callers (scripts, tests).
            print(f"Receipt raster needs {height_px} lines; capped to "
                  f"RASTER_HEIGHT_PX={RASTER_HEIGHT_PX}, top of the receipt "
                  f"is cut")
            height_px = RASTER_HEIGHT_PX
    try:
        gs = subprocess.run(
            ["gs", "-dQUIET", "-dSAFER", "-dBATCH", "-dNOPAUSE", "-dNOPROMPT",
             "-sOutputFile=%stdout",
             "-sDEVICE=pbmraw", f"-r{RASTER_DPI_X}x{RASTER_DPI_Y}",
             f"-g{width_px}x{height_px}",
             # -dFIXEDMEDIA: pins the device to -g; without it gs resizes
             # the device to the PDF page, breaking the 384 px width.
             "-dFIXEDMEDIA",
             "-dTextAlphaBits=4", "-dGraphicsAlphaBits=1",
             pdf_path],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
            timeout=GS_TIMEOUT)
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(f"gs timed out after {GS_TIMEOUT}s") from e
    except subprocess.CalledProcessError as e:
        stderr = (e.stderr or b"").decode(errors="ignore").strip()
        raise RuntimeError(f"gs failed rc={e.returncode}: "
                           f"{stderr[-500:] or '(no stderr)'}") from e
    out, _pages = escpos.render_all(gs.stdout, settings, profile)
    return out


DEVICE_WRITE_TIMEOUT = 30    # seconds a stalled device may block one job
DEVICE_WRITE_POLL = 0.5      # select() slice while waiting for writability


def _write_device(path, data):
    """Write data to a character device or regular file, all of it.

    O_NONBLOCK plus select() means a printer that stops draining its buffer
    (flow control deasserted, power-cycled after open, usblp stuck) cannot
    block the only print worker forever: the write fails with ETIMEDOUT
    after DEVICE_WRITE_TIMEOUT and the next job can try again. O_SYNC so
    bytes hit the printer before we report success. Errors, EBUSY included,
    propagate as OSError; send_raw_to_printer retries EBUSY.
    """
    fd = os.open(path, os.O_WRONLY | os.O_SYNC | os.O_NONBLOCK | os.O_TRUNC)
    deadline = time.monotonic() + DEVICE_WRITE_TIMEOUT
    try:
        written = 0
        while written < len(data):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise OSError(
                    errno.ETIMEDOUT,
                    f"device did not accept data within "
                    f"{DEVICE_WRITE_TIMEOUT:g}s")
            try:
                _, ready, _ = select.select(
                    [], [fd], [], min(remaining, DEVICE_WRITE_POLL))
            except InterruptedError:
                continue
            if not ready:
                continue
            try:
                n = os.write(fd, data[written:])
            except BlockingIOError:
                continue     # buffer full; select() again until the deadline
            if n <= 0:
                raise OSError(errno.EIO, "device accepted 0 bytes")
            written += n
        return written
    finally:
        os.close(fd)


DEVICE_BUSY_RETRIES = 8      # EBUSY: paper poll or another job holds usblp
DEVICE_BUSY_BACKOFF = 0.25   # seconds between retries (2s worst case)


def write_device_retrying(path, data):
    """_write_device with EBUSY retried (see send_raw_to_printer); returns bytes written."""
    last_err = None
    for attempt in range(DEVICE_BUSY_RETRIES):
        try:
            return _write_device(path, data)
        except OSError as e:
            if e.errno != errno.EBUSY:
                raise
            last_err = e
            if attempt + 1 < DEVICE_BUSY_RETRIES:
                print(f"Device busy (attempt {attempt + 1}/"
                      f"{DEVICE_BUSY_RETRIES}); retrying shortly")
                time.sleep(DEVICE_BUSY_BACKOFF)
            else:
                print(f"Device busy (attempt {attempt + 1}/"
                      f"{DEVICE_BUSY_RETRIES}); giving up")
    raise last_err


def send_raw_to_printer(escpos_bytes, device=None):
    """Deliver a pre-rendered ESC/POS bytestring to the printer.

    Writes directly to the printer character device (PRINTER_DEVICE, or the
    `device` captured with the job's other snapshots). CUPS is out of the
    data path: its file: backend refuses raw queues (a PPD is required), so
    such jobs complete with zero bytes. A direct write delivers the bytes or
    raises.

    EBUSY is retried, not fatal: the 60s paper poll holds the device for
    up to a second (usblp allows a single opener), and falling through
    from there to lp would be the old silent-loss black hole again.
    Enodev/EIO are reported loudly and left failing - no fake success.
    """
    device = printer_device if device is None else device
    if not device:
        raise RuntimeError("PRINTER_DEVICE is not set; no printer to write to")
    n = write_device_retrying(device, escpos_bytes)
    print(f"Wrote {n} ESC/POS bytes to {device}.")


def print_job(title, message):
    """Full pipeline for one MQTT message: PDF, raster, ESC/POS, device."""
    # One snapshot per job. The settings watcher calls
    # apply_runtime_settings() on another thread, which switches the ESC/POS
    # paper profile; without this a save mid-job could lay the PDF out for
    # one width and rasterise/clamp it for another (a garbled or clipped
    # receipt). Everything below uses the snapshot, so the change applies to
    # the next job instead.
    profile = escpos.current_paper_profile()
    width_px = _raster_width(profile)
    settings = escpos.EscposSettings.from_env(settings_store.runtime_env())
    device = printer_device

    fd, pdf_path = tempfile.mkstemp(prefix="print_job_", suffix=".pdf")
    os.close(fd)
    try:
        page_height_pt = generate_pdf(title, message, pdf_path, profile)
        escpos_bytes = pdf_to_escpos(pdf_path, settings, page_height_pt,
                                     profile=profile, width_px=width_px)
    finally:
        try:
            os.unlink(pdf_path)
        except OSError:
            pass

    send_raw_to_printer(escpos_bytes, device)
    print(f"Printed {len(escpos_bytes)} ESC/POS bytes.")


def online_receipt_message():
    """(title, message) for the receipt printed once after a successful boot."""
    started = (datetime.now().astimezone()
               .strftime("%Y-%m-%d %H:%M:%S %Z").strip())
    message = ("The receipt printer server is online.\n\n"
               f"Printer: {printer_device or 'not set'}\n"
               f"Broker: {broker}:{broker_port}\n"
               f"Topic: {topic}\n"
               f"Started: {started}")
    return "ReceiptMQTT online", message


def announce_online(worker=None):
    """Log the online state and queue the boot receipt when enabled.

    Called once per process, after the first broker connection whose command
    subscription was granted. The receipt goes through the normal print
    worker, so a missing printer only reports a failed job instead of keeping
    the handler from going online.
    """
    print(f"ReceiptMQTT online: printer {printer_device or 'not set'}, "
          f"broker {broker}:{broker_port}, topic {topic}")
    if not BOOT_RECEIPT:
        return False
    title, message = online_receipt_message()
    worker = get_worker() if worker is None else worker
    queued = worker.submit(lambda: print_job(title, message), label=title)
    if queued:
        print(f"Online receipt queued: {title}")
    else:
        print(f"Online receipt not queued (print queue busy): {title}")
    return queued


if __name__ == "__main__":
    client = None if mqtt is None else new_mqtt_client()

    for line in startup_warnings():
        print(line)
    if HA_DISCOVERY:
        print(f"Home Assistant discovery prefix: {discovery_object_id()} "
              f"(broker ACL needs: {discovery_acl()})")
    if client is not None:
        apply_connection_settings(client)
    _CLIENT = client

    client.on_connect = on_connect
    client.on_subscribe = on_subscribe
    client.on_disconnect = on_disconnect
    client.on_message = on_message

    # docker stop -> SIGTERM -> graceful_shutdown() on a helper thread ->
    # SHUTDOWN_DONE, which the loop below waits on before stopping paho.
    install_term_handler(client)

    # Panel changes are picked up from the settings file: paper width and
    # printer device on the next job, broker/login by reconnecting below.
    reload_event = threading.Event()
    start_settings_watcher(client, reload_event)

    try:
        while True:
            if reload_event.is_set():
                reload_event.clear()
                try:
                    apply_connection_settings(client)
                except Exception as e:
                    # Same as the prepare lambda below: a reload must not
                    # exit the handler (it did when a second tls_set() raised).
                    print(f"Could not apply the new connection settings yet: {e}")
                print("Reconnecting with the settings from the control panel...")
            if SHUTDOWN.is_set():
                SHUTDOWN_DONE.wait(SHUTDOWN_WAIT)
                break
            # current_broker() re-reads host and port before every attempt,
            # and apply_connection_settings() re-applies login/TLS/will, so a
            # broker change made while the broker was down is still used.
            if not connect_with_retry(
                    client, broker, broker_port, 60,
                    reload_event=reload_event,
                    target=current_broker,
                    prepare=lambda: apply_connection_settings(client)):
                if reload_event.is_set():
                    continue   # settings changed mid-wait: re-read and redial
                SHUTDOWN_DONE.wait(SHUTDOWN_WAIT)
                break          # shutdown
            if SHUTDOWN.is_set() or reload_event.is_set():
                # A stop or settings change that landed while connect() was
                # in flight: do not enter the network loop only to tear it
                # down again.
                if SHUTDOWN.is_set():
                    SHUTDOWN_DONE.wait(SHUTDOWN_WAIT)
                try:
                    client.disconnect()
                except Exception as e:
                    print(f"Could not disconnect after a late stop: {e}")
                if reload_event.is_set():
                    continue
                break
            # paho's network thread drives the session. The worker,
            # availability and panel threads publish too, and publishing
            # while loop_forever() runs on this thread is not supported, so
            # the main thread only waits here while loop_start()'s thread
            # does the network I/O.
            client.loop_start()
            try:
                while not SHUTDOWN.is_set() and not reload_event.is_set():
                    network_thread = getattr(client, "_thread", None)
                    if (network_thread is not None
                            and not network_thread.is_alive()):
                        break       # the network loop stopped on its own
                    SHUTDOWN.wait(RECONNECT_POLL)
            finally:
                # loop_stop() joins the network thread, so make sure the
                # connection is closed first or the join can wait forever.
                if SHUTDOWN.is_set():
                    SHUTDOWN_DONE.wait(SHUTDOWN_WAIT)
                if reload_event.is_set() or SHUTDOWN.is_set():
                    try:
                        client.disconnect()
                    except Exception as e:
                        print(f"Could not disconnect before stopping the "
                              f"MQTT loop: {e}")
                try:
                    client.loop_stop()
                except Exception as e:
                    print(f"Could not stop the MQTT loop cleanly: {e}")
            if SHUTDOWN.is_set():
                break
            # Otherwise a settings change or a dead network loop: redial
            # (the next iteration re-applies the settings first).
            continue
    except Exception as e:
        print(f"Failed to start MQTT handler: {e}")
        raise SystemExit(1)
    finally:
        shutdown_worker()
