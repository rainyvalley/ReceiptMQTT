"""Pytest bootstrap: make app/ importable (the modules live flat in app/)."""

import os
import sys
from pathlib import Path

import pytest

APP_DIR = Path(__file__).resolve().parent.parent / "app"
sys.path.insert(0, str(APP_DIR))

# web_control_panel refuses to start without ADMIN_PASS; the panel tests
# import it, so a test default must exist before that import.
os.environ.setdefault("ADMIN_PASS", "test-panel-pass")


@pytest.fixture(autouse=True)
def _fresh_intake_log():
    """The per-message intake log throttle is process-global.

    Every test must start able to print its first intake line; otherwise the
    order of the suite (all inside one throttle window) would decide which
    capsys assertions see their line.
    """
    import printer_mqtt_handler

    printer_mqtt_handler.reset_intake_log()
    yield


@pytest.fixture
def settings_file(tmp_path, monkeypatch):
    """An isolated settings file with every settings environment variable off.

    Shared by the panel test classes. It used to be copied into each class,
    and only one copy cleared PAPER_DEVICE, so the other classes could pick
    up a host device through the legacy alias.
    """
    import escpos
    import settings_store

    path = tmp_path / "settings.json"
    monkeypatch.setattr(settings_store, "SETTINGS_FILE", str(path))
    for key in settings_store.KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("PAPER_DEVICE", raising=False)
    before = escpos.PAPER_WIDTH_MM
    yield path
    escpos.apply_paper_width(before)
