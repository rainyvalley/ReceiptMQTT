"""Tests for settings_store: precedence, validation, atomic saves."""

import json
import os
import threading

import pytest

import escpos
import settings_store


@pytest.fixture(autouse=True)
def _restore_paper_profile():
    """validate() may import escpos; keep the default profile afterwards."""
    before = escpos.PAPER_WIDTH_MM
    yield
    escpos.apply_paper_width(before)


class TestDefaults:
    def test_nothing_set_uses_defaults(self, tmp_path):
        values = settings_store.effective(env={}, path=tmp_path / "s.json")
        assert values["PAPER_WIDTH_MM"] == "48"
        assert values["MQTT_BROKER"] == "localhost"
        assert values["MQTT_TOPIC"] == "printer/commands"
        assert values["MQTT_AVAILABILITY_TOPIC"] == "printer/availability"
        assert values["PRINTER_DEVICE"] == "/dev/usb/lp1"

    def test_environment_wins_over_saved_value(self, tmp_path):
        path = tmp_path / "s.json"
        settings_store.save({"MQTT_BROKER": "panel-host",
                             "MQTT_TOPIC": "panel/commands"}, path)
        values = settings_store.effective(env={"MQTT_BROKER": "env-host"},
                                          path=path)
        assert values["MQTT_BROKER"] == "env-host"
        assert values["MQTT_TOPIC"] == "panel/commands"
        assert settings_store.locked(env={"MQTT_BROKER": "env-host"})[
            "MQTT_BROKER"] is True
        assert settings_store.locked(env={})["MQTT_BROKER"] is False

    def test_blank_environment_value_is_not_an_override(self, tmp_path):
        path = tmp_path / "s.json"
        settings_store.save({"MQTT_BROKER": "panel-host"}, path)
        values = settings_store.effective(env={"MQTT_BROKER": "   "}, path=path)
        assert values["MQTT_BROKER"] == "panel-host"
        assert settings_store.locked(env={"MQTT_BROKER": "   "})[
            "MQTT_BROKER"] is False

    def test_environment_credentials_keep_whitespace(self, tmp_path):
        # A leading/trailing space can be part of a username or password;
        # trimming it sent the wrong credential to the broker. Emptiness is
        # still judged on the stripped value.
        values = settings_store.effective(
            env={"MQTT_USERNAME": " printer ", "MQTT_PASSWORD": "  s3cret  "},
            path=tmp_path / "s.json")
        assert values["MQTT_USERNAME"] == " printer "
        assert values["MQTT_PASSWORD"] == "  s3cret  "
        assert settings_store.env_value(
            "MQTT_PASSWORD", {"MQTT_PASSWORD": "  s3cret  "}) == "  s3cret  "

    def test_blank_credentials_are_still_not_overrides(self, tmp_path):
        path = tmp_path / "s.json"
        settings_store.save({"MQTT_PASSWORD": "saved"}, path)
        values = settings_store.effective(env={"MQTT_PASSWORD": "   "},
                                          path=path)
        assert values["MQTT_PASSWORD"] == "saved"
        assert settings_store.locked(env={"MQTT_PASSWORD": "   "})[
            "MQTT_PASSWORD"] is False

    def test_paper_device_env_name_also_overrides(self, tmp_path):
        values = settings_store.effective(
            env={"PAPER_DEVICE": "/dev/usb/lp9"}, path=tmp_path / "s.json")
        assert values["PRINTER_DEVICE"] == "/dev/usb/lp9"
        assert settings_store.locked(
            env={"PAPER_DEVICE": "/dev/usb/lp9"})["PRINTER_DEVICE"] is True


class TestSaveAndLoad:
    def test_roundtrip_is_private(self, tmp_path):
        path = tmp_path / "s.json"
        settings_store.save({"PAPER_WIDTH_MM": "58",
                             "MQTT_TOPIC": "kitchen/commands"}, path)
        assert settings_store.effective(env={}, path=path)["PAPER_WIDTH_MM"] == "58"
        assert oct(path.stat().st_mode & 0o777) == "0o600"
        assert json.loads(path.read_text())["MQTT_TOPIC"] == "kitchen/commands"

    def test_unknown_keys_are_dropped(self, tmp_path):
        path = tmp_path / "s.json"
        path.write_text(json.dumps({"MQTT_TOPIC": "a/b", "NOT_A_SETTING": 1}))
        assert settings_store.stored(path) == {"MQTT_TOPIC": "a/b"}

    def test_broken_file_is_refused_not_read_as_empty(self, tmp_path):
        # Folding a broken file into {} silently restored default broker and
        # login, and the next panel save replaced the file with just the
        # submitted fields. It must stop instead.
        path = tmp_path / "s.json"
        path.write_text("{not json")
        with pytest.raises(settings_store.SettingsUnreadable) as excinfo:
            settings_store.stored(path)
        message = str(excinfo.value)
        assert "Cannot read the settings file" in message
        assert "Refusing to use defaults" in message

    def test_unreadable_file_aborts_effective_and_update(self, tmp_path,
                                                        monkeypatch):
        # PermissionError after a root-run save left the file 0600 root-owned.
        path = tmp_path / "s.json"
        settings_store.save({"MQTT_BROKER": "mqtt.lan"}, path)
        before = path.read_text()
        real_open = open

        def deny_reads(file, *args, **kwargs):
            mode = args[0] if args else kwargs.get("mode", "r")
            if os.fspath(file) == os.fspath(path) and "r" in mode:
                raise PermissionError(13, "Permission denied", str(path))
            return real_open(file, *args, **kwargs)

        monkeypatch.setattr("builtins.open", deny_reads)
        with pytest.raises(settings_store.SettingsUnreadable,
                           match="Cannot read the settings file"):
            settings_store.stored(path)
        with pytest.raises(settings_store.SettingsUnreadable):
            settings_store.effective(env={}, path=path)
        # A panel save must refuse rather than overwrite the file with the
        # handful of fields it was given.
        with pytest.raises(settings_store.SettingsUnreadable):
            settings_store.update({"PAPER_WIDTH_MM": "58"}, env={}, path=path)
        assert path.read_text() == before

    def test_fingerprint_changes_after_save(self, tmp_path):
        path = tmp_path / "s.json"
        assert settings_store.fingerprint(path) is None
        settings_store.save({"MQTT_TOPIC": "a/b"}, path)
        assert settings_store.fingerprint(path) is not None
        before = settings_store.fingerprint(path)
        settings_store.save({"MQTT_TOPIC": "a/c"}, path)
        assert settings_store.fingerprint(path) != before

    def test_save_fsyncs_the_file_and_its_directory(self, tmp_path,
                                                    monkeypatch):
        # The rename is atomic only after the new file's data and the
        # directory entry are on disk; otherwise a crash can leave an empty
        # settings.json, which the entrypoint's supervisor restarts on.
        calls = []
        monkeypatch.setattr(settings_store.os, "fsync", calls.append)
        path = tmp_path / "s.json"
        settings_store.save({"MQTT_BROKER": "mqtt.lan"}, path)
        assert len(calls) == 2                 # the temp file, then the dir
        assert settings_store.stored(path) == {"MQTT_BROKER": "mqtt.lan"}


class TestUpdate:
    def test_saves_submitted_values(self, tmp_path):
        path = tmp_path / "s.json"
        result = settings_store.update({"PAPER_WIDTH_MM": "58"}, env={}, path=path)
        assert result["saved"] is True and result["errors"] == []
        assert settings_store.stored(path)["PAPER_WIDTH_MM"] == "58"

    def test_environment_locked_key_is_ignored(self, tmp_path):
        path = tmp_path / "s.json"
        result = settings_store.update(
            {"MQTT_BROKER": "panel-host", "PAPER_WIDTH_MM": "80"},
            env={"MQTT_BROKER": "env-host"}, path=path)
        assert result["saved"] is True
        assert result["ignored_locked"] == ["MQTT_BROKER"]
        assert settings_store.stored(path) == {"PAPER_WIDTH_MM": "80"}

    def test_panel_credentials_keep_whitespace(self, tmp_path):
        path = tmp_path / "s.json"
        result = settings_store.update(
            {"MQTT_USERNAME": " printer ", "MQTT_PASSWORD": "  s3cret  "},
            env={}, path=path)
        assert result["saved"] is True, result["errors"]
        assert settings_store.stored(path)["MQTT_PASSWORD"] == "  s3cret  "
        values = settings_store.effective(env={}, path=path)
        assert values["MQTT_USERNAME"] == " printer "
        assert values["MQTT_PASSWORD"] == "  s3cret  "

    def test_concurrent_updates_do_not_lose_a_save(self, tmp_path,
                                                   monkeypatch):
        # Two panel threads each read the file before either writes. Without
        # the update lock both merge onto the same base and the second write
        # silently drops the first thread's field.
        path = tmp_path / "s.json"
        gate = threading.Barrier(2, timeout=1.0)
        real_save = settings_store.save

        def coordinated_save(values, path=None):
            try:
                gate.wait()
            except threading.BrokenBarrierError:
                pass            # serialized by the lock: proceed alone
            real_save(values, path)

        monkeypatch.setattr(settings_store, "save", coordinated_save)
        results = []

        def write(key, value):
            results.append(settings_store.update({key: value}, env={},
                                                 path=path))

        threads = [threading.Thread(target=write,
                                    args=("PAPER_WIDTH_MM", "58")),
                   threading.Thread(target=write,
                                    args=("EXTRA_FEED_MM", "12"))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
        assert [r["saved"] for r in results] == [True, True]
        stored = settings_store.stored(path)
        assert stored["PAPER_WIDTH_MM"] == "58"
        assert stored["EXTRA_FEED_MM"] == "12"

    def test_unchanged_prefilled_missing_device_does_not_block_other_saves(
            self, tmp_path):
        # The panel posts the whole form, so the effective device comes back
        # with an unrelated change. If that device is not present on this
        # host (unplugged, or a plain `docker run` without the mapping),
        # re-validating the unchanged prefill must not reject the save.
        path = tmp_path / "s.json"
        default_device = settings_store.DEFAULTS["PRINTER_DEVICE"]
        result = settings_store.update(
            {"PRINTER_DEVICE": default_device, "MQTT_BROKER": "broker.local"},
            env={}, path=path)
        assert result["saved"] is True, result["errors"]
        saved = settings_store.stored(path)
        assert saved == {"MQTT_BROKER": "broker.local"}

    def test_changed_missing_device_is_still_refused(self, tmp_path):
        # Only the unchanged prefill is skipped; a genuinely different path
        # still has to exist.
        path = tmp_path / "s.json"
        result = settings_store.update(
            {"PRINTER_DEVICE": "/dev/definitely-not-here",
             "MQTT_BROKER": "broker.local"}, env={}, path=path)
        assert result["saved"] is False
        assert any("character device" in e for e in result["errors"])
        assert not path.exists()

    @pytest.mark.parametrize("values,message", [
        ({"PAPER_WIDTH_MM": "57"}, "PAPER_WIDTH_MM must be 48, 58 or 80"),
        ({"PRINTER_DEVICE": "usb/lp0"}, "PRINTER_DEVICE must be an absolute path"),
        ({"PRINTER_DEVICE": "/"}, "PRINTER_DEVICE must be an absolute path"),
        ({"MQTT_BROKER": "  "}, "MQTT_BROKER must be a hostname or address"),
        ({"MQTT_TOPIC": "printer/#"}, "MQTT_TOPIC must be a plain MQTT topic"),
        ({"MQTT_PAPER_TOPIC": "+/paper"}, "plain MQTT topic"),
        ({"MQTT_LAST_ERROR_TOPIC": "$SYS/x"}, "plain MQTT topic"),
        ({"MQTT_USERNAME": "bad\nuser"}, "control characters"),
    ])
    def test_invalid_values_are_refused(self, tmp_path, values, message):
        path = tmp_path / "s.json"
        result = settings_store.update(values, env={}, path=path)
        assert result["saved"] is False
        assert any(message in error for error in result["errors"])
        assert not path.exists()


class TestPrinterDevice:
    """Panel-saved devices must be real character devices, or a /tmp file."""

    def test_character_device_is_accepted(self, tmp_path):
        if not os.path.exists("/dev/null"):
            pytest.skip("/dev/null not available")
        result = settings_store.update(
            {"PRINTER_DEVICE": "/dev/null"}, env={}, path=tmp_path / "s.json")
        assert result["saved"] is True and result["errors"] == []

    def test_regular_file_under_temp_dir_is_accepted_for_smoke_tests(
            self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings_store.tempfile, "gettempdir",
                            lambda: str(tmp_path))
        fake = tmp_path / "out.bin"
        fake.write_bytes(b"")
        result = settings_store.update(
            {"PRINTER_DEVICE": str(fake)}, env={}, path=tmp_path / "s.json")
        assert result["saved"] is True, result["errors"]

    def test_regular_file_elsewhere_is_refused(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings_store.tempfile, "gettempdir",
                            lambda: str(tmp_path / "only-here"))
        other = tmp_path / "elsewhere.bin"
        other.write_bytes(b"")
        result = settings_store.update(
            {"PRINTER_DEVICE": str(other)}, env={}, path=tmp_path / "s.json")
        assert result["saved"] is False
        assert any("character device" in e for e in result["errors"])
        assert not (tmp_path / "s.json").exists()

    def test_symlink_to_character_device_is_refused(self, tmp_path):
        if not os.path.exists("/dev/null"):
            pytest.skip("/dev/null not available")
        link = tmp_path / "null-link"
        link.symlink_to("/dev/null")
        result = settings_store.update(
            {"PRINTER_DEVICE": str(link)}, env={},
            path=tmp_path / "s.json")
        assert result["saved"] is False
        assert any("character device" in e for e in result["errors"])

    def test_symlink_out_of_temp_dir_is_refused(self, tmp_path, monkeypatch):
        allowed = tmp_path / "allowed"
        allowed.mkdir()
        monkeypatch.setattr(settings_store.tempfile, "gettempdir",
                            lambda: str(allowed))
        outside = tmp_path / "outside.bin"
        outside.write_bytes(b"")
        (allowed / "link").symlink_to(outside)
        result = settings_store.update(
            {"PRINTER_DEVICE": str(allowed / "link")}, env={},
            path=tmp_path / "s.json")
        assert result["saved"] is False
        assert any("character device" in e for e in result["errors"])

    def test_missing_path_is_refused(self, tmp_path):
        result = settings_store.update(
            {"PRINTER_DEVICE": "/dev/definitely-not-here"},
            env={}, path=tmp_path / "s.json")
        assert result["saved"] is False
        assert any("character device" in e for e in result["errors"])

    def test_fifo_and_directory_are_refused(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings_store.tempfile, "gettempdir",
                            lambda: str(tmp_path))
        fifo = tmp_path / "fifo"
        os.mkfifo(fifo)
        for value in (str(fifo), str(tmp_path)):
            result = settings_store.update(
                {"PRINTER_DEVICE": value}, env={}, path=tmp_path / "s.json")
            assert result["saved"] is False, value
            assert any("character device" in e for e in result["errors"])

    def test_environment_override_is_not_checked(self, tmp_path):
        # Compose/.env values stay unrestricted: update() skips locked keys,
        # so an unplugged printer configured there does not block the panel.
        result = settings_store.update(
            {"PAPER_WIDTH_MM": "58"}, env={"PRINTER_DEVICE": "/dev/absent"},
            path=tmp_path / "s.json")
        assert result["saved"] is True
        values = settings_store.effective(
            env={"PRINTER_DEVICE": "/dev/absent"}, path=tmp_path / "s.json")
        assert values["PRINTER_DEVICE"] == "/dev/absent"


class TestTopicPrefix:
    def test_default_prefix_builds_every_topic(self, tmp_path):
        values = settings_store.effective(env={}, path=tmp_path / "s.json")
        assert values["MQTT_TOPIC_PREFIX"] == "printer"
        assert values["MQTT_TOPIC"] == "printer/commands"
        assert values["MQTT_AVAILABILITY_TOPIC"] == "printer/availability"
        assert values["MQTT_PAPER_TOPIC"] == "printer/paper"
        assert values["MQTT_PAPER_LOW_TOPIC"] == "printer/paper_low"
        assert values["MQTT_LAST_ERROR_TOPIC"] == "printer/last_error"
        assert values["MQTT_DROPPED_TOTAL_TOPIC"] == "printer/dropped_total"
        assert values["MQTT_FAILED_TOTAL_TOPIC"] == "printer/failed_total"

    def test_saved_prefix_moves_every_topic(self, tmp_path):
        path = tmp_path / "s.json"
        result = settings_store.update(
            {"MQTT_TOPIC_PREFIX": "receiptprinter2/"}, env={}, path=path)
        assert result["saved"] is True
        values = settings_store.effective(env={}, path=path)
        assert values["MQTT_TOPIC_PREFIX"] == "receiptprinter2"
        assert values["MQTT_TOPIC"] == "receiptprinter2/commands"
        assert values["MQTT_FAILED_TOTAL_TOPIC"] == "receiptprinter2/failed_total"
        assert settings_store.stored(path) == {
            "MQTT_TOPIC_PREFIX": "receiptprinter2"}

    def test_per_topic_environment_still_wins(self, tmp_path):
        path = tmp_path / "s.json"
        settings_store.save({"MQTT_TOPIC_PREFIX": "printer_two"}, path)
        values = settings_store.effective(
            env={"MQTT_PAPER_TOPIC": "custom/paper"}, path=path)
        assert values["MQTT_PAPER_TOPIC"] == "custom/paper"
        assert values["MQTT_TOPIC"] == "printer_two/commands"

    def test_old_per_topic_values_survive_until_a_prefix_is_saved(self, tmp_path):
        path = tmp_path / "s.json"
        settings_store.save({"MQTT_TOPIC": "legacy/commands"}, path)
        values = settings_store.effective(env={}, path=path)
        assert values["MQTT_TOPIC"] == "legacy/commands"
        assert values["MQTT_PAPER_TOPIC"] == "printer/paper"
        settings_store.update({"MQTT_TOPIC_PREFIX": "newprinter"},
                              env={}, path=path)
        values = settings_store.effective(env={}, path=path)
        assert values["MQTT_TOPIC"] == "newprinter/commands"
        assert "MQTT_TOPIC" not in settings_store.stored(path)

    def test_env_prefix_is_normalized_like_the_panel(self, tmp_path):
        # `.env` used to bypass validation, so MQTT_TOPIC_PREFIX=kitchen/
        # produced kitchen//commands and the printer subscribed to a topic
        # nobody publishes to.
        values = settings_store.effective(
            env={"MQTT_TOPIC_PREFIX": "kitchen/"}, path=tmp_path / "s.json")
        assert values["MQTT_TOPIC_PREFIX"] == "kitchen"
        assert values["MQTT_TOPIC"] == "kitchen/commands"
        assert "//" not in values["MQTT_TOPIC"]

    @pytest.mark.parametrize("value", ["/kitchen", "$SYS", "kitchen/#",
                                       "bad prefix"])
    def test_invalid_env_prefix_falls_back_to_default(self, tmp_path, capsys,
                                                      value):
        values = settings_store.effective(
            env={"MQTT_TOPIC_PREFIX": value}, path=tmp_path / "s.json")
        assert values["MQTT_TOPIC_PREFIX"] == "printer"
        assert values["MQTT_TOPIC"] == "printer/commands"
        assert "Ignoring invalid MQTT_TOPIC_PREFIX" in capsys.readouterr().out

    def test_invalid_env_prefix_warning_is_printed_once(self, tmp_path,
                                                        capsys):
        env = {"MQTT_TOPIC_PREFIX": "bad prefix twice-test"}
        for _ in range(3):
            values = settings_store.effective(env=env,
                                              path=tmp_path / "s.json")
            assert values["MQTT_TOPIC_PREFIX"] == "printer"
        out = capsys.readouterr().out
        assert out.count("Ignoring invalid MQTT_TOPIC_PREFIX") == 1

    @pytest.mark.parametrize("bad", [
        "printer/#", "$SYS/paper", "bad topic", "paper\nFORGED"])
    def test_invalid_env_topic_override_falls_back_to_prefix(
            self, tmp_path, capsys, bad):
        values = settings_store.effective(
            env={"MQTT_PAPER_TOPIC": bad}, path=tmp_path / "s.json")
        assert values["MQTT_PAPER_TOPIC"] == "printer/paper"
        assert "Ignoring invalid MQTT_PAPER_TOPIC" in capsys.readouterr().out

    def test_env_prefix_overrides_legacy_per_topic_values(self, tmp_path):
        # A prefix from env/panel owns every topic. Saved per-topic values
        # from before the prefix existed must not win over it.
        path = tmp_path / "s.json"
        settings_store.save({"MQTT_TOPIC": "legacy/commands",
                             "MQTT_PAPER_TOPIC": "legacy/paper"}, path)
        values = settings_store.effective(
            env={"MQTT_TOPIC_PREFIX": "kitchen"}, path=path)
        assert values["MQTT_TOPIC"] == "kitchen/commands"
        assert values["MQTT_PAPER_TOPIC"] == "kitchen/paper"

    def test_unrelated_save_keeps_legacy_per_topic_values(self, tmp_path):
        # The panel always submits its prefilled prefix. Saving an unrelated
        # field must not delete custom per-topic settings.
        path = tmp_path / "s.json"
        settings_store.save({"MQTT_TOPIC": "legacy/commands"}, path)
        result = settings_store.update(
            {"MQTT_TOPIC_PREFIX": "printer", "PAPER_WIDTH_MM": "58"},
            env={}, path=path)
        assert result["saved"] is True
        stored = settings_store.stored(path)
        assert stored["MQTT_TOPIC"] == "legacy/commands"
        assert "MQTT_TOPIC_PREFIX" not in stored
        assert stored["PAPER_WIDTH_MM"] == "58"
        assert settings_store.effective(env={}, path=path)[
            "MQTT_TOPIC"] == "legacy/commands"

    def test_changing_the_prefix_drops_legacy_per_topic_values(self, tmp_path):
        path = tmp_path / "s.json"
        settings_store.save({"MQTT_TOPIC": "legacy/commands"}, path)
        result = settings_store.update(
            {"MQTT_TOPIC_PREFIX": "kitchen"}, env={}, path=path)
        assert result["saved"] is True
        assert "MQTT_TOPIC" not in settings_store.stored(path)
        assert settings_store.effective(env={}, path=path)[
            "MQTT_TOPIC"] == "kitchen/commands"

    @pytest.mark.parametrize("env_prefix", [None, "kitchen"])
    def test_prefix_keeps_every_non_topic_setting(self, tmp_path, env_prefix):
        # A saved or environment prefix replaces only the per-topic values.
        # Masking the whole file used to reset broker, login, device, paper
        # width and extra feed to their defaults whenever a prefix existed.
        path = tmp_path / "s.json"
        settings_store.save({
            "PAPER_WIDTH_MM": "80",
            "EXTRA_FEED_MM": "5",
            "MQTT_BROKER": "mqtt.lan",
            "MQTT_USERNAME": "printer",
            "MQTT_PASSWORD": "pw",
            "PRINTER_DEVICE": "/dev/usb/lp7",
        }, path)
        env = {}
        if env_prefix is None:
            assert settings_store.update({"MQTT_TOPIC_PREFIX": "kitchen"},
                                         env=env, path=path)["saved"] is True
        else:
            env = {"MQTT_TOPIC_PREFIX": env_prefix}
        values = settings_store.effective(env=env, path=path)
        assert values["MQTT_TOPIC_PREFIX"] == "kitchen"
        assert values["PAPER_WIDTH_MM"] == "80"
        assert values["EXTRA_FEED_MM"] == "5"
        assert values["MQTT_BROKER"] == "mqtt.lan"
        assert values["MQTT_USERNAME"] == "printer"
        assert values["MQTT_PASSWORD"] == "pw"
        assert values["PRINTER_DEVICE"] == "/dev/usb/lp7"
        assert values["MQTT_TOPIC"] == "kitchen/commands"

    @pytest.mark.parametrize("value,message", [
        ("", "plain topic prefix"),
        ("/leading", "plain topic prefix"),
        ("$sys", "plain topic prefix"),
        ("bad prefix", "plain topic prefix"),
        ("a/#", "plain topic prefix"),
    ])
    def test_invalid_prefix_is_refused(self, tmp_path, value, message):
        result = settings_store.update(
            {"MQTT_TOPIC_PREFIX": value}, env={}, path=tmp_path / "s.json")
        assert result["saved"] is False
        assert any(message in error for error in result["errors"])


class TestExtraFeed:
    def test_default_is_zero_and_saved_value_applies(self, tmp_path):
        path = tmp_path / "s.json"
        assert settings_store.effective(env={}, path=path)["EXTRA_FEED_MM"] == "0"
        assert settings_store.update({"EXTRA_FEED_MM": "12"},
                                     env={}, path=path)["saved"] is True
        assert settings_store.effective(env={}, path=path)["EXTRA_FEED_MM"] == "12"

    @pytest.mark.parametrize("value", ["-1", "251", "abc", "1.5"])
    def test_must_be_whole_mm_in_range(self, tmp_path, value):
        result = settings_store.update(
            {"EXTRA_FEED_MM": value}, env={}, path=tmp_path / "s.json")
        assert result["saved"] is False
        assert any("EXTRA_FEED_MM" in error for error in result["errors"])
