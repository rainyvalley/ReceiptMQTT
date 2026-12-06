"""Tests for the entrypoint.sh helpers.

The script returns early when it is sourced (BASH_SOURCE != $0), so these run
its functions in bash without starting gunicorn or the MQTT handler.
"""

import json
import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

ENTRYPOINT = Path(__file__).resolve().parent.parent / "entrypoint.sh"


def run_bash(script, env=None):
    """Source the entrypoint, then run `script`, in one bash process."""
    full_env = dict(os.environ)
    full_env.pop("APP_USER", None)
    full_env.pop("SETTINGS_FILE", None)
    if env:
        full_env.update(env)
    return subprocess.run(
        ["bash", "-c", f"source {shlex.quote(str(ENTRYPOINT))}\n{script}"],
        capture_output=True, text=True, env=full_env)


def current_user():
    return subprocess.run(["id", "-un"], capture_output=True, text=True,
                          check=True).stdout.strip()


def test_sourcing_starts_nothing_and_needs_no_admin_pass():
    # The run-only guard must come before the ADMIN_PASS check; the whole
    # suite depends on sourcing being a no-op.
    r = run_bash("echo sourced-ok")
    assert r.returncode == 0, r.stderr
    assert "sourced-ok" in r.stdout


def test_saved_printer_device_reads_the_panel_value(tmp_path):
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"PRINTER_DEVICE": "  /dev/usb/lp9  "}))
    r = run_bash(
        f'printf "%s" "$(saved_printer_device {shlex.quote(str(settings))})"')
    assert r.returncode == 0, r.stderr
    assert r.stdout == "/dev/usb/lp9"


@pytest.mark.parametrize("content", [
    None,                                   # file does not exist
    "not json",
    '{"OTHER": "x"}',                       # no PRINTER_DEVICE
    '{"PRINTER_DEVICE": 5}',                # not a string
    '{"PRINTER_DEVICE": "   "}',            # empty after stripping
    '["not", "an", "object"]',              # valid JSON, no .get()
    '"string"',
    'null',
])
def test_saved_printer_device_ignores_missing_or_bad_values(tmp_path, content):
    settings = tmp_path / "settings.json"
    if content is not None:
        settings.write_text(content)
    r = run_bash(
        f'printf "%s" "$(saved_printer_device {shlex.quote(str(settings))})"')
    assert r.returncode == 0, r.stderr
    assert r.stdout == ""


def test_repair_settings_ownership_fixes_the_file_and_temp_files(tmp_path):
    settings = tmp_path / "settings.json"
    settings.write_text("{}")
    leftover = tmp_path / ".settings-abc123"
    leftover.write_text("{}")
    for path in (settings, leftover):
        path.chmod(0o644)
    user = current_user()
    r = run_bash("repair_settings_ownership",
                 env={"SETTINGS_FILE": str(settings), "APP_USER": user})
    assert r.returncode == 0, r.stderr
    for path in (settings, leftover):
        assert path.stat().st_mode & 0o777 == 0o600
        assert path.stat().st_uid == os.getuid()
    assert "Repaired ownership" in r.stdout


def test_repair_settings_ownership_is_quiet_when_nothing_changed(tmp_path):
    # Logging "Repaired" on every start hid the one start where a root-run
    # save had actually left the file unreadable to the app user.
    settings = tmp_path / "settings.json"
    settings.write_text("{}")
    settings.chmod(0o600)
    user = current_user()
    r = run_bash("repair_settings_ownership",
                 env={"SETTINGS_FILE": str(settings), "APP_USER": user})
    assert r.returncode == 0, r.stderr
    assert "Repaired ownership" not in r.stdout


def test_repair_settings_ownership_skips_symlinks(tmp_path):
    target = tmp_path / "real-settings.json"
    target.write_text("{}")
    target.chmod(0o644)
    link = tmp_path / "settings.json"
    link.symlink_to(target)
    r = run_bash("repair_settings_ownership",
                 env={"SETTINGS_FILE": str(link),
                      "APP_USER": current_user()})
    assert r.returncode == 0, r.stderr
    assert "symlink" in r.stdout
    # The target is somebody's real file; its mode must be left alone.
    assert target.stat().st_mode & 0o777 == 0o644


def test_repair_settings_ownership_hands_every_file_to_the_app_user(tmp_path):
    # chmod alone is not enough: a root-run save leaves the file root-owned,
    # and the next start as 'receipt' cannot read it. Use a PATH shim so the
    # test sees every chown invocation without needing root.
    settings = tmp_path / "settings.json"
    settings.write_text("{}")
    leftover = tmp_path / ".settings-abc123"
    leftover.write_text("{}")
    log = tmp_path / "chown.log"
    bindir = tmp_path / "bin"
    bindir.mkdir()
    shim = bindir / "chown"
    shim.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> {shlex.quote(str(log))}\n')
    shim.chmod(0o755)
    user = current_user()
    r = run_bash("repair_settings_ownership",
                 env={"SETTINGS_FILE": str(settings), "APP_USER": user,
                      "PATH": f"{bindir}:{os.environ.get('PATH', '')}"})
    assert r.returncode == 0, r.stderr
    calls = log.read_text()
    for path in (settings, leftover):
        assert f"{user}:{user} {path}" in calls


def test_tls_pair_loads_rejects_a_broken_pair(tmp_path):
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    cert.write_text("not a certificate")
    key.write_text("not a key")
    r = run_bash(f"tls_pair_loads {shlex.quote(str(cert))} "
                 f"{shlex.quote(str(key))}")
    assert r.returncode != 0


@pytest.mark.skipif(not shutil.which("openssl"), reason="openssl not installed")
def test_tls_pair_loads_accepts_a_real_pair(tmp_path):
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
         "-keyout", str(key), "-out", str(cert), "-days", "1",
         "-subj", "/CN=localhost"],
        check=True, capture_output=True)
    r = run_bash(f"tls_pair_loads {shlex.quote(str(cert))} "
                 f"{shlex.quote(str(key))}")
    assert r.returncode == 0, r.stderr


def test_supervise_stops_the_survivor_and_returns_the_first_status(tmp_path):
    # One child exits 3 at once, the other would sleep; supervise must stop
    # the survivor and hand the first status to the caller so the container
    # exits non-zero and Docker's restart policy fires.
    script = (
        "bash -c 'exit 3' & PANEL=$!\n"
        "sleep 30 & HANDLER=$!\n"
        'supervise "$PANEL" "$HANDLER"\n'
        "STATUS=$?\n"
        'if kill -0 "$HANDLER" 2>/dev/null; then '
        "echo survivor-alive; else echo survivor-stopped; fi\n"
        'echo "status=$STATUS"\n'
    )
    r = run_bash(script)
    assert r.returncode == 0, r.stderr
    assert "survivor-stopped" in r.stdout
    assert "status=3" in r.stdout
