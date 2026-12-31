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
import threading

SETTINGS_FILE = os.getenv("SETTINGS_FILE") or "/app/data/settings.json"

_WARN_LOCK = threading.Lock()
_WARNED = set()


def _warn_once(key, message):
    """Print an invalid-setting warning only once per process/raw value."""
    with _WARN_LOCK:
        if key in _WARNED:
            return
        _WARNED.add(key)
    print(message)


def _valid_topic(value):
    """Same constraints panel validation applies to a plain MQTT topic."""
    return (bool(value)
            and not value.startswith("$")
            and not any(ch in "#+" or ch.isspace() for ch in value)
            and not any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
            and len(value) <= 65535)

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

# Credentials are stored and used exactly as given: leading or trailing spaces
# can be part of a password, so they must not be trimmed the way hostnames and
# topics are. Emptiness is still judged on the stripped value.
RAW_VALUE_KEYS = frozenset({"MQTT_USERNAME", "MQTT_PASSWORD"})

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
            return raw if key in RAW_VALUE_KEYS else raw.strip()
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


class SettingsUnreadable(RuntimeError):
    """The settings file exists but cannot be read.

    Treating this as "no settings" silently reverts the broker, login and
    topics to their defaults, and the next panel save would replace the
    unreadable file with only the submitted fields. Callers must stop
    instead: effective() aborts startup and update() refuses to write.
    """


def _unreadable_message(path, exc):
    """Explain why the file cannot be read and what to fix, for the log."""
    try:
        st = os.stat(path)
        details = (f"owner uid={st.st_uid} gid={st.st_gid}, "
                   f"mode={oct(stat.S_IMODE(st.st_mode))}")
    except OSError:
        details = "file details unavailable"
    return (f"Cannot read the settings file {path}: {exc} ({details}). "
            "Refusing to use defaults, because saving them would overwrite "
            "the stored settings. Fix its owner/mode or remove it.")


def stored(path=None):
    """What the panel has saved; a missing file is empty.

    Only FileNotFoundError means "nothing saved". Any other OSError (for
    example EACCES after a root-run save left the file 0600 root-owned) or
    an invalid JSON document raises SettingsUnreadable: folding those into
    {} would apply the wrong broker and let the next save destroy the file.
    """
    path = path or SETTINGS_FILE
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise SettingsUnreadable(_unreadable_message(path, exc)) from exc
    if not isinstance(data, dict):
        raise SettingsUnreadable(
            f"Settings file {path} is not a JSON object; refusing to "
            "replace it with defaults")
    return {key: str(value) for key, value in data.items()
            if key in KEYS and value is not None}


def normalize_prefix(value):
    """A usable topic prefix, or None when `value` cannot be one.

    Both the panel (validate) and the environment (effective) go through
    this, so `kitchen/` means `kitchen` in `.env` exactly as it does in the
    panel instead of building `kitchen//commands`.
    """
    value = (value or "").strip().rstrip("/")
    if (not value or value.startswith(("/", "$"))
            or any(ch in "#+" for ch in value)
            or any(ch.isspace() for ch in value)
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
            or len(value) > MAX_LENGTHS["MQTT_TOPIC_PREFIX"]):
        return None
    return value


def effective(env=None, path=None):
    """Final values: environment override, else panel value, else default.

    All topics are built from `MQTT_TOPIC_PREFIX` (`<prefix>/commands`,
    `<prefix>/availability`, ...). A per-topic environment variable still
    wins, and per-topic values saved before the prefix existed are honoured
    until a prefix is saved or set.
    """
    saved = stored(path)
    env_prefix = env_value("MQTT_TOPIC_PREFIX", env)
    if env_prefix is not None:
        normalized = normalize_prefix(env_prefix)
        if normalized is None:
            _warn_once(("env-prefix", env_prefix),
                       f"Ignoring invalid MQTT_TOPIC_PREFIX={env_prefix!r}; "
                       "using the saved prefix or the default")
            env_prefix = None
        else:
            env_prefix = normalized
    stored_prefix = saved.get("MQTT_TOPIC_PREFIX")
    if stored_prefix is not None:
        normalized = normalize_prefix(stored_prefix)
        if normalized is None:
            _warn_once(("saved-prefix", stored_prefix),
                       f"Ignoring invalid saved MQTT_TOPIC_PREFIX="
                       f"{stored_prefix!r}; using the default")
            stored_prefix = None
        else:
            stored_prefix = normalized
    prefix = (env_prefix or stored_prefix or DEFAULTS["MQTT_TOPIC_PREFIX"])
    # A prefix (from env or panel) replaces older per-topic panel values;
    # without one, those legacy per-topic values still apply.
    saved_topics = {} if (env_prefix or stored_prefix) else saved

    values = {"MQTT_TOPIC_PREFIX": prefix}
    for key in KEYS:
        if key == "MQTT_TOPIC_PREFIX":
            continue
        override = env_value(key, env)
        source = "env"
        if override is None and key in TOPIC_SUFFIXES:
            override = saved_topics.get(key)
            source = "saved"
        if override is not None and key in TOPIC_SUFFIXES:
            if not _valid_topic(override):
                fallback = f"{prefix}/{TOPIC_SUFFIXES[key]}"
                label = (f"{key}" if source == "env" else f"saved {key}")
                _warn_once(("topic", source, key, override),
                           f"Ignoring invalid {label}={override!r}; "
                           f"using {fallback}")
                override = None
        if override is not None:
            values[key] = override
        elif key in TOPIC_SUFFIXES:
            values[key] = f"{prefix}/{TOPIC_SUFFIXES[key]}"
        else:
            # Non-topic values always come from the whole saved file, whether
            # or not a prefix masked the old per-topic entries above.
            values[key] = saved.get(key, DEFAULTS[key])
    return values


def _is_allowed_device(path):
    """True for a printer character device, or a regular file under /tmp.

    The panel only accepts a device that exists and is a character device:
    a typo or an unplugged printer would otherwise be saved happily and
    every later job would fail on the worker. The one regular-file exception
    is a path under /tmp, which is how scripts/smoke_test.sh (and hardware-
    free tests) feed the pipeline without a printer. Symlinks are rejected
    (lstat), so a link cannot smuggle in another device or file.
    """
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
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
        if raw is None:
            value = ""
        elif key in RAW_VALUE_KEYS:
            value = str(raw)
        else:
            value = str(raw).strip()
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
            normalized = normalize_prefix(value)
            if normalized is None:
                errors.append("MQTT_TOPIC_PREFIX must be a plain topic prefix")
                continue
            value = normalized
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
            # Flush the bytes to disk before the rename publishes the name.
            # os.replace() alone is only atomic against a crash of this
            # process, not a power loss: without this fsync a crash can leave
            # an empty settings.json, which is unreadable and makes the
            # entrypoint's supervisor restart in a loop.
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        # Persist the directory entry for the rename as well (best effort:
        # some filesystems do not allow fsync on a directory).
        try:
            dir_fd = os.open(directory, os.O_RDONLY)
        except OSError:
            dir_fd = None
        if dir_fd is not None:
            try:
                os.fsync(dir_fd)
            except OSError:
                pass
            finally:
                os.close(dir_fd)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# Panel requests each run in their own gunicorn thread. Without this lock two
# concurrent saves both read the same file and the later write silently
# discards the other save's field (a lost update).
_UPDATE_LOCK = threading.Lock()


def update(values, env=None, path=None):
    """Validate and store panel changes; environment-locked keys are ignored."""
    path = path or SETTINGS_FILE
    locks = locked(env)
    wanted = {key: value for key, value in values.items() if key in KEYS}
    # The panel always posts its prefilled device along with the field the
    # operator edited. When that prefill is unchanged there is nothing to
    # validate: the device may be unplugged, or missing from a plain
    # `docker run` that did not map it, and re-checking it would block every
    # unrelated save. Mirrors the unchanged-prefix handling below.
    if not locks.get("PRINTER_DEVICE") and "PRINTER_DEVICE" in wanted:
        submitted = wanted["PRINTER_DEVICE"]
        submitted = "" if submitted is None else str(submitted).strip()
        try:
            current_device = effective(env, path)["PRINTER_DEVICE"]
        except SettingsUnreadable:
            current_device = None       # stored() below reports it
        if current_device is not None and submitted == current_device:
            del wanted["PRINTER_DEVICE"]
    ignored = sorted(key for key in wanted if locks[key])
    clean, errors = validate({k: v for k, v in wanted.items() if not locks[k]})
    if errors:
        return {"saved": False, "errors": errors, "ignored_locked": ignored}
    with _UPDATE_LOCK:
        merged = stored(path)
        if "MQTT_TOPIC_PREFIX" in clean:
            # The prefix now owns every topic, but the panel always submits its
            # prefilled prefix. Drop older per-topic panel values only when the
            # prefix actually changes; otherwise a save of an unrelated field
            # (paper width, say) would silently delete custom topic settings.
            previous_prefix = (merged.get("MQTT_TOPIC_PREFIX")
                               or DEFAULTS["MQTT_TOPIC_PREFIX"])
            if clean["MQTT_TOPIC_PREFIX"] != previous_prefix:
                for key in TOPIC_KEYS:
                    merged.pop(key, None)
            elif "MQTT_TOPIC_PREFIX" not in merged:
                # Submitting the prefilled default is not a change. Not storing
                # it keeps the file's legacy per-topic values in effect instead
                # of letting an all-default prefix mask them.
                del clean["MQTT_TOPIC_PREFIX"]
        merged.update(clean)
        save(merged, path)
    return {"saved": True, "errors": [], "ignored_locked": ignored}


def runtime_env(env=None, path=None):
    """os.environ plus the panel values, for EscposSettings.from_env()."""
    merged = dict(os.environ if env is None else env)
    merged.update(effective(env, path))
    return merged


def runtime_status_path(path=None):
    """Where the handler writes live state for the panel's /status.

    Next to the settings file, so the panel and the handler (separate
    processes) share it with no extra mount or environment variable.
    """
    settings = path or SETTINGS_FILE
    return os.path.join(os.path.dirname(settings) or ".",
                        "handler-status.json")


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
