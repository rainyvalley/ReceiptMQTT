"""Panel-editable settings, with the container environment taking precedence.

The web panel stores what it changes in one JSON file (`/app/data/settings.json`
by default). A variable that is set and non-empty in the environment is an
override: the panel shows that field read-only and never writes it. Docker
Compose and `.env` therefore keep working exactly as before, while a plain
`docker run` deployment can be configured from the panel.

Values are always strings and are validated before they are written. The file
holds the MQTT password, so it is written 0600 inside a 0700 directory.
"""

import json
import os
import stat
import sys
import tempfile

SETTINGS_FILE = os.getenv("SETTINGS_FILE") or "/app/data/settings.json"

KEYS = ("PAPER_WIDTH_MM", "EXTRA_FEED_MM", "MQTT_BROKER", "MQTT_USERNAME",
        "MQTT_PASSWORD",
        "MQTT_TOPIC_PREFIX", "MQTT_TOPIC", "MQTT_AVAILABILITY_TOPIC",
        "MQTT_PAPER_TOPIC", "MQTT_PAPER_LOW_TOPIC",
        "MQTT_LAST_ERROR_TOPIC", "MQTT_DROPPED_TOTAL_TOPIC",
        "MQTT_FAILED_TOTAL_TOPIC", "PRINTER_DEVICE")

# One prefix owns all the topics. Changing it per printer is what keeps two
# devices on one broker apart.
TOPIC_SUFFIXES = {
    "MQTT_TOPIC": "commands",
    "MQTT_AVAILABILITY_TOPIC": "availability",
    "MQTT_PAPER_TOPIC": "paper",
    "MQTT_PAPER_LOW_TOPIC": "paper_low",
    "MQTT_LAST_ERROR_TOPIC": "last_error",
    "MQTT_DROPPED_TOTAL_TOPIC": "dropped_total",
    "MQTT_FAILED_TOTAL_TOPIC": "failed_total",
}

TOPIC_KEYS = tuple(TOPIC_SUFFIXES)

# Used when neither the environment nor the panel provides a value. The panel
# starts from these, so its form shows what the app would do anyway.
DEFAULTS = {
    "PAPER_WIDTH_MM": "48",
    "EXTRA_FEED_MM": "0",
    "MQTT_TOPIC_PREFIX": "printer",
    "MQTT_BROKER": "localhost",
    "MQTT_USERNAME": "",
    "MQTT_PASSWORD": "",
    "MQTT_TOPIC": "printer/commands",
    "MQTT_AVAILABILITY_TOPIC": "printer/availability",
    "MQTT_PAPER_TOPIC": "printer/paper",
    "MQTT_PAPER_LOW_TOPIC": "printer/paper_low",
    "MQTT_LAST_ERROR_TOPIC": "printer/last_error",
    "MQTT_DROPPED_TOTAL_TOPIC": "printer/dropped_total",
    "MQTT_FAILED_TOTAL_TOPIC": "printer/failed_total",
    "PRINTER_DEVICE": "/dev/usb/lp1",
}

# PRINTER_DEVICE has a second, older environment name; treat both as overrides.
ENV_NAMES = {"PRINTER_DEVICE": ("PRINTER_DEVICE", "PAPER_DEVICE")}

MAX_LENGTHS = {
    "MQTT_BROKER": 253,
    "MQTT_USERNAME": 256,
    "MQTT_PASSWORD": 1024,
    "PRINTER_DEVICE": 4096,
    "MQTT_TOPIC_PREFIX": 65535,
    "MQTT_TOPIC": 65535,
    "MQTT_AVAILABILITY_TOPIC": 65535,
    "MQTT_PAPER_TOPIC": 65535,
    "MQTT_PAPER_LOW_TOPIC": 65535,
    "MQTT_LAST_ERROR_TOPIC": 65535,
    "MQTT_DROPPED_TOTAL_TOPIC": 65535,
    "MQTT_FAILED_TOTAL_TOPIC": 65535,
}


def env_value(key, env=None):
    """The environment override for one key, or None when it is not set."""
    env = os.environ if env is None else env
    for name in ENV_NAMES.get(key, (key,)):
        raw = env.get(name)
        if raw is not None and raw.strip():
            return raw.strip()
    return None


def env_int(name, default, minimum=None, env=None, stream=None):
    """Integer environment variable; unset, junk or too-small values use default.

    `minimum` is optional because callers differ: queue sizes must be at
    least one, while the printer's numeric option indexes may legitimately be
    zero. Warnings go to `stream` (stdout by default) so callers that have
    always logged to stderr can keep doing so.
    """
    env = os.environ if env is None else env
    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    stream = sys.stdout if stream is None else stream
    try:
        value = int(raw)
    except ValueError:
        print(f"Ignoring invalid {name}={raw!r}; using {default}", file=stream)
        return default
    if minimum is not None and value < minimum:
        print(f"Ignoring {name}={value} (minimum {minimum}); using {default}",
              file=stream)
        return default
    return value


def locked(env=None):
    """Which keys the environment controls and the panel must not change."""
    return {key: env_value(key, env) is not None for key in KEYS}


def stored(path=None):
    """What the panel has saved. Missing or broken files read as empty."""
    path = path or SETTINGS_FILE
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        print(f"Ignoring unreadable settings file {path}: {exc}")
        return {}
    if not isinstance(data, dict):
        print(f"Ignoring settings file {path}: not a JSON object")
        return {}
    return {key: str(value) for key, value in data.items()
            if key in KEYS and value is not None}


def effective(env=None, path=None):
    """Final values: environment override, else panel value, else default.

    All topics are built from `MQTT_TOPIC_PREFIX` (`<prefix>/commands`,
    `<prefix>/availability`, ...). A per-topic environment variable still
    wins, and per-topic values saved before the prefix existed are honoured
    until a prefix is saved or set.
    """
    saved = stored(path)
    env_prefix = env_value("MQTT_TOPIC_PREFIX", env)
    stored_prefix = saved.get("MQTT_TOPIC_PREFIX")
    prefix = (env_prefix or stored_prefix or DEFAULTS["MQTT_TOPIC_PREFIX"])
    # A prefix (from env or panel) replaces older per-topic panel values.
    saved_topics = {} if (env_prefix or stored_prefix) else saved

    values = {"MQTT_TOPIC_PREFIX": prefix}
    for key in KEYS:
        if key == "MQTT_TOPIC_PREFIX":
            continue
        override = env_value(key, env)
        if override is None and key in TOPIC_SUFFIXES:
            override = saved_topics.get(key)
        if override is not None:
            values[key] = override
        elif key in TOPIC_SUFFIXES:
            values[key] = f"{prefix}/{TOPIC_SUFFIXES[key]}"
        else:
            values[key] = saved_topics.get(key, DEFAULTS[key])
    return values


def _is_allowed_device(path):
    """True for a printer character device, or a regular file under /tmp.

    The panel only accepts a device that exists and is a character device:
    a typo or an unplugged printer would otherwise be saved happily and
    every later job would fail on the worker. The one regular-file exception
    is a path under /tmp, which is how scripts/smoke_test.sh (and hardware-
    free tests) feed the pipeline without a printer. The path is resolved
    first, so a symlink cannot smuggle in another file.
    """
    try:
        st = os.stat(path)
    except OSError:
        return False
    if stat.S_ISCHR(st.st_mode):
        return True
    if not stat.S_ISREG(st.st_mode):
        return False
    real = os.path.realpath(path)
    tmp = os.path.realpath(tempfile.gettempdir())
    return real == tmp or real.startswith(tmp + os.sep)


def validate(values):
    """(clean values, errors) for the keys that were submitted.

    Only panel-originated values reach this: settings_store.update() skips
    environment-locked keys, so PRINTER_DEVICE from Compose/.env (or a plain
    `docker run -e`) is never checked against the hardware the panel process
    can see. That override stays unrestricted, as before.
    """
    clean, errors = {}, []
    for key, raw in values.items():
        if key not in KEYS:
            continue
        value = "" if raw is None else str(raw).strip()
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
            errors.append(f"{key} contains control characters")
            continue
        if key == "PAPER_WIDTH_MM":
            import escpos
            allowed = {str(mm) for mm in escpos.PAPER_PROFILES}
            if value not in allowed:
                errors.append("PAPER_WIDTH_MM must be 48, 58 or 80")
                continue
        elif key == "EXTRA_FEED_MM":
            try:
                number = int(value)
            except ValueError:
                number = -1
            if not 0 <= number <= 250:
                errors.append("EXTRA_FEED_MM must be a whole number of "
                              "millimetres from 0 to 250")
                continue
            value = str(number)
        elif key == "PRINTER_DEVICE":
            if not value.startswith("/") or value == "/":
                errors.append("PRINTER_DEVICE must be an absolute path")
                continue
            if not _is_allowed_device(value):
                errors.append("PRINTER_DEVICE must be an existing character "
                              "device (a regular file under /tmp is allowed "
                              "for smoke tests)")
                continue
        elif key == "MQTT_BROKER":
            if not value or any(ch.isspace() for ch in value):
                errors.append("MQTT_BROKER must be a hostname or address")
                continue
        elif key == "MQTT_TOPIC_PREFIX":
            value = value.rstrip("/")
            if (not value or value.startswith(("/", "$"))
                    or any(ch in "#+" for ch in value)
                    or any(ch.isspace() for ch in value)):
                errors.append("MQTT_TOPIC_PREFIX must be a plain topic prefix")
                continue
        elif key in TOPIC_KEYS:
            # These are publish topics, so wildcards are not valid, and a
            # leading $ would aim at the broker's own topics.
            if (not value or value.startswith("$")
                    or any(ch in "#+" for ch in value)
                    or any(ch.isspace() for ch in value)):
                errors.append(f"{key} must be a plain MQTT topic")
                continue
        limit = MAX_LENGTHS.get(key)
        if limit is not None and len(value) > limit:
            errors.append(f"{key} is longer than {limit} characters")
            continue
        clean[key] = value
    return clean, errors


def save(values, path=None):
    """Write the settings atomically, readable only by the app user."""
    path = path or SETTINGS_FILE
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".settings-", dir=directory, text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(values, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def update(values, env=None, path=None):
    """Validate and store panel changes; environment-locked keys are ignored."""
    path = path or SETTINGS_FILE
    locks = locked(env)
    wanted = {key: value for key, value in values.items() if key in KEYS}
    ignored = sorted(key for key in wanted if locks[key])
    clean, errors = validate({k: v for k, v in wanted.items() if not locks[k]})
    if errors:
        return {"saved": False, "errors": errors, "ignored_locked": ignored}
    merged = stored(path)
    if "MQTT_TOPIC_PREFIX" in clean:
        # The prefix now owns every topic; drop older per-topic panel values.
        for key in TOPIC_KEYS:
            merged.pop(key, None)
    merged.update(clean)
    save(merged, path)
    return {"saved": True, "errors": [], "ignored_locked": ignored}


def runtime_env(env=None, path=None):
    """os.environ plus the panel values, for EscposSettings.from_env()."""
    merged = dict(os.environ if env is None else env)
    merged.update(effective(env, path))
    return merged


def fingerprint(path=None):
    """Identity of the settings file, for change detection by the handler.

    The inode is part of it because save() writes a new file and renames it
    into place, so every save changes it. Some filesystems (overlayfs,
    network mounts) stamp timestamps with coarse granularity, where two quick
    saves of same-length values share one (mtime, size) pair and the watcher
    would miss the second change.
    """
    path = path or SETTINGS_FILE
    try:
        stat = os.stat(path)
        return (stat.st_ino, stat.st_mtime_ns, stat.st_size)
    except OSError:
        return None
