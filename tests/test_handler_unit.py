"""Unit tests for printer_mqtt_handler: MQTT intake, device retries, PDF maths.

Offline throughout: the send path is exercised via monkeypatched writes and
ghostscript is replaced by a fake subprocess returning canned PBM raster.
"""

import ast
import errno
import inspect
import json
import os
import subprocess
import threading
import time
import types

import pytest

import escpos
import printer_mqtt_handler as h
import settings_store


class FakeMsg:
    """Minimum surface of a paho client message."""

    def __init__(self, payload, topic="printer/commands"):
        self.payload = payload
        self.topic = topic


class FakeClient:
    def __init__(self, mid=7, subscribe_result=None):
        self.subscriptions = []
        self.mid = mid
        self.subscribe_result = ((0, mid) if subscribe_result is None
                                 else subscribe_result)

    def subscribe(self, *args, **kwargs):
        self.subscriptions.append((args, kwargs))
        return self.subscribe_result

    def publish(self, *args, **kwargs):
        pass


def grant_subscription(client, qos=(1,)):
    """Deliver the SUBACK paho sends for the SUBSCRIBE on_connect issued."""
    h.on_subscribe(client, None, client.mid, qos)


@pytest.fixture(autouse=True)
def clean_mqtt_connection_state(monkeypatch):
    """Connection callbacks share process globals; isolate them per test."""
    monkeypatch.setattr(h, "AVAILABILITY_THREAD", None)
    monkeypatch.setattr(h, "SUBSCRIPTION_REFUSED", False)
    monkeypatch.setattr(h, "_PENDING_SUBSCRIBE_MID", None)
    monkeypatch.setattr(h, "SUBSCRIPTION_RETRY_THREAD", None)
    # A denial must not leave a 30s retry thread running between tests; the
    # retry path is exercised directly in TestSubscriptionRetry.
    monkeypatch.setattr(h, "_start_subscription_retry", lambda client: None)
    # Tests that assert the boot receipt opt back in to it.
    monkeypatch.setattr(h, "ANNOUNCED", True)


@pytest.fixture(autouse=True)
def fresh_worker():
    """Each test gets its own print worker (and none leaks out)."""
    h.shutdown_worker()
    yield
    h.shutdown_worker()


@pytest.fixture
def recorded_jobs(monkeypatch):
    calls = []

    def fake_print_job(title, message):
        calls.append((title, message))

    monkeypatch.setattr(h, "print_job", fake_print_job)
    return calls


# ------------------------------------------------------------------ on_message

class TestOnMessage:
    def test_good_payload_dispatches_print_job(self, recorded_jobs):
        raw = json.dumps({"printer_name": "ReceiptPrinter",
                          "title": "Alert", "message": "hello"}).encode()
        h.on_message(None, None, FakeMsg(raw))
        h.flush_jobs()
        assert recorded_jobs == [("Alert", "hello")]

    @pytest.mark.parametrize("flag", [True, 1])
    def test_retained_message_not_printed(self, recorded_jobs, flag):
        # paho 2.x sets a bool; paho 1.6 (the image's version) sets an int.
        raw = json.dumps({"printer_name": "P", "message": "old"}).encode()
        msg = FakeMsg(raw)
        msg.retain = flag
        h.on_message(None, None, msg)
        h.flush_jobs()
        assert recorded_jobs == []

    def test_overlong_first_word_adds_no_blank_line(self, tmp_path):
        seen = []
        orig = h.canvas.Canvas.drawString
        h.canvas.Canvas.drawString = lambda self, x, y, t, *a, **k: seen.append(t)
        try:
            h.generate_pdf("T", "W" * 80 + " tail", str(tmp_path / "a.pdf"))
        finally:
            h.canvas.Canvas.drawString = orig
        assert "" not in seen

    def test_defaults_for_missing_title_and_message(self, recorded_jobs):
        raw = json.dumps({"printer_name": "P"}).encode()
        h.on_message(None, None, FakeMsg(raw))
        h.flush_jobs()
        assert recorded_jobs == [("Print Job", "No message provided")]

    def test_bad_json_never_reaches_print_job(self, recorded_jobs, capsys):
        h.on_message(None, None, FakeMsg(b"{not json"))
        h.flush_jobs()
        assert recorded_jobs == []
        assert "Error decoding JSON" in capsys.readouterr().out

    def test_missing_printer_name_rejected(self, recorded_jobs, capsys):
        raw = json.dumps({"title": "T", "message": "m"}).encode()
        h.on_message(None, None, FakeMsg(raw))
        h.flush_jobs()
        assert recorded_jobs == []
        assert "Missing 'printer_name'" in capsys.readouterr().out

    def test_empty_printer_name_rejected(self, recorded_jobs):
        raw = json.dumps({"printer_name": ""}).encode()
        h.on_message(None, None, FakeMsg(raw))
        h.flush_jobs()
        assert recorded_jobs == []

    def test_oversized_message_truncated(self, recorded_jobs):
        raw = json.dumps({"printer_name": "P",
                          "message": "x" * (h.MAX_MESSAGE_CHARS + 5000)}).encode()
        h.on_message(None, None, FakeMsg(raw))
        h.flush_jobs()
        assert len(recorded_jobs) == 1
        assert len(recorded_jobs[0][1]) == h.MAX_MESSAGE_CHARS

    @pytest.mark.parametrize("title,message,expected", [
        (123, 4.5, ("123", "4.5")),
        (None, None, ("Print Job", "No message provided")),
        (["a", "b"], {"k": "v"}, ("['a', 'b']", "{'k': 'v'}")),
        (True, False, ("True", "False")),
        ("", "", ("Print Job", "No message provided")),
    ])
    def test_non_string_title_and_message_coerced(
            self, recorded_jobs, title, message, expected):
        raw = json.dumps({"printer_name": "P", "title": title,
                          "message": message}).encode()
        h.on_message(None, None, FakeMsg(raw))
        h.flush_jobs()
        assert recorded_jobs == [expected]

    def test_json_null_title_and_message_use_defaults(self, recorded_jobs):
        raw = json.dumps({"printer_name": "P", "title": None,
                          "message": None}).encode()
        h.on_message(None, None, FakeMsg(raw))
        h.flush_jobs()
        assert recorded_jobs == [("Print Job", "No message provided")]

    def test_unexpected_handler_error_is_not_reported_as_non_object(
            self, monkeypatch, capsys):
        class BrokenPayload(dict):
            def get(self, key, default=None):
                raise RuntimeError("boom in get")

        events = []

        class Worker:
            def reject(self, label, detail):
                events.append((label, detail))

        monkeypatch.setattr(h.json, "loads", lambda text: BrokenPayload())
        monkeypatch.setattr(h, "get_worker", lambda: Worker())
        raw = json.dumps({"printer_name": "P"}).encode()
        h.on_message(None, None, FakeMsg(raw))
        out = capsys.readouterr().out
        assert "RuntimeError: boom in get" in out
        assert len(events) == 1
        assert "internal error: RuntimeError: boom in get" in events[0][1]
        assert "not a JSON object" not in events[0][1]

    def test_control_characters_in_topic_are_escaped_in_log(
            self, recorded_jobs, capsys):
        raw = json.dumps({"printer_name": "P", "message": "m"}).encode()
        h.on_message(None, None,
                     FakeMsg(raw, topic="printer/commands\nFORGED"))
        h.flush_jobs()
        out = capsys.readouterr().out
        assert "printer/commands\\nFORGED" in out
        assert "printer/commands\nFORGED" not in out

    def test_long_title_capped(self, recorded_jobs):
        raw = json.dumps({"printer_name": "P", "title": "T" * 1000,
                          "message": "m"}).encode()
        h.on_message(None, None, FakeMsg(raw))
        h.flush_jobs()
        assert recorded_jobs[0][0] == "T" * h.MAX_TITLE_CHARS

    def test_non_string_message_truncated_after_coercion(self, recorded_jobs):
        raw = json.dumps({"printer_name": "P",
                          "message": [1] * h.MAX_MESSAGE_CHARS}).encode()
        h.on_message(None, None, FakeMsg(raw))
        h.flush_jobs()
        assert len(recorded_jobs[0][1]) == h.MAX_MESSAGE_CHARS

    def test_invalid_utf8_bytes_dropped_not_replaced(self, recorded_jobs):
        # one raw 0xFF byte inside the JSON string; decode(errors="ignore")
        # must drop it, not turn it into U+FFFD (which the WinAnsi fonts in
        # reportlab cannot encode and would silently kill the receipt)
        raw = b'{"printer_name": "P", "message": "ok \xff done"}'
        h.on_message(None, None, FakeMsg(raw))
        h.flush_jobs()
        assert len(recorded_jobs) == 1
        message = recorded_jobs[0][1]
        assert "�" not in message
        assert message == "ok  done"           # byte dropped, not replaced

    def test_print_job_failure_is_caught(self, monkeypatch):
        def boom(title, message):
            raise RuntimeError("gs exploded")
        # on_message resolves print_job from the module namespace at call
        # time, so patch the real one this time instead of the fixture.
        monkeypatch.setattr(h, "print_job", boom)
        raw = json.dumps({"printer_name": "P"}).encode()
        h.on_message(None, None, FakeMsg(raw))   # must not raise
        h.flush_jobs()

    def test_intake_flood_logs_one_line_per_window(self, capsys, monkeypatch):
        # An unauthenticated flood must not write one log line per message:
        # malformed, oversized and rate-limited messages all share the
        # throttled intake logger.
        now = [1000.0]
        monkeypatch.setattr(h.time, "monotonic", lambda: now[0])
        for _ in range(20):
            h.on_message(None, None, FakeMsg(b"{not json"))
        now[0] += h.INTAKE_LOG_INTERVAL + 0.1
        h.on_message(None, None, FakeMsg(b"{not json"))
        out = capsys.readouterr().out
        assert out.count("Error decoding JSON") == 2
        assert "(19 more suppressed)" in out

    def test_received_logged_only_after_the_job_is_accepted(
            self, capsys, monkeypatch):
        raw = json.dumps({"printer_name": "P", "message": "m"}).encode()

        class Refusing:
            def submit(self, job, label=""):
                return False

            def reject(self, label, detail):
                pass

        monkeypatch.setattr(h, "get_worker", lambda: Refusing())
        h.on_message(None, None, FakeMsg(raw))
        assert "Received message" not in capsys.readouterr().out

        class Accepting(Refusing):
            def submit(self, job, label=""):
                return True

        monkeypatch.setattr(h, "get_worker", lambda: Accepting())
        h.on_message(None, None, FakeMsg(raw))
        assert "Received message on topic printer/commands" in (
            capsys.readouterr().out)


# ----------------------------------------------------------- send_raw_to_printer

class TestSendRawToPrinter:
    PAYLOAD = b"\x1b@\x1d\x76\x30"

    def test_direct_success(self, monkeypatch):
        written = {}
        monkeypatch.setattr(h, "_write_device",
                            lambda path, data: written.update(path=path,
                                                              data=data) or len(data))
        monkeypatch.setattr(h, "printer_device", "/tmp/dev")
        h.send_raw_to_printer(self.PAYLOAD)
        assert written == {"path": "/tmp/dev", "data": self.PAYLOAD}

    def test_busy_then_success_retries(self, monkeypatch):
        attempts = []
        real_len = len(self.PAYLOAD)

        def flaky(path, data):
            attempts.append(path)
            if len(attempts) < 4:
                raise OSError(errno.EBUSY, "Device busy")
            return real_len

        sleeps = []
        monkeypatch.setattr(h, "_write_device", flaky)
        monkeypatch.setattr(h, "printer_device", "/tmp/dev")
        monkeypatch.setattr(h.time, "sleep", lambda s: sleeps.append(s))
        h.send_raw_to_printer(self.PAYLOAD)
        assert len(attempts) == 4
        assert sleeps == [h.DEVICE_BUSY_BACKOFF] * 3

    def test_persistent_busy_raises_last_error(self, monkeypatch):
        attempts = []

        def busy(path, data):
            attempts.append(path)
            raise OSError(errno.EBUSY, "Device busy")

        monkeypatch.setattr(h, "_write_device", busy)
        monkeypatch.setattr(h, "printer_device", "/tmp/dev")
        monkeypatch.setattr(h.time, "sleep", lambda s: None)
        with pytest.raises(OSError) as exc:
            h.send_raw_to_printer(self.PAYLOAD)
        assert exc.value.errno == errno.EBUSY
        assert len(attempts) == h.DEVICE_BUSY_RETRIES

    def test_final_busy_attempt_does_not_announce_or_sleep_retry(
            self, monkeypatch, capsys):
        monkeypatch.setattr(h, "DEVICE_BUSY_RETRIES", 2)
        attempts = []

        def busy(path, data):
            attempts.append(1)
            raise OSError(errno.EBUSY, "Device busy")

        monkeypatch.setattr(h, "_write_device", busy)
        sleeps = []
        monkeypatch.setattr(h.time, "sleep", lambda s: sleeps.append(s))
        with pytest.raises(OSError):
            h.write_device_retrying("/tmp/dev", b"data")
        assert len(attempts) == 2
        assert len(sleeps) == 1
        out = capsys.readouterr().out
        assert out.count("retrying shortly") == 1
        assert "giving up" in out

    def test_other_errno_fails_immediately(self, monkeypatch):
        attempts = []

        def io_error(path, data):
            attempts.append(path)
            raise OSError(errno.EIO, "I/O error")

        monkeypatch.setattr(h, "_write_device", io_error)
        monkeypatch.setattr(h, "printer_device", "/tmp/dev")
        monkeypatch.setattr(h.time, "sleep", lambda s: None)
        with pytest.raises(OSError) as exc:
            h.send_raw_to_printer(self.PAYLOAD)
        assert exc.value.errno == errno.EIO
        assert len(attempts) == 1

    def test_no_device_configured_raises(self, monkeypatch):
        monkeypatch.setattr(h, "printer_device", "")
        with pytest.raises(RuntimeError, match="PRINTER_DEVICE"):
            h.send_raw_to_printer(self.PAYLOAD)

    def test_partial_writes_drained(self, monkeypatch):
        # os.write may accept fewer bytes than handed to it; the loop in
        # _write_device must keep going until everything is written.
        chunks = []
        monkeypatch.setattr(h.os, "write",
                            lambda fd, data: chunks.append(data) or 2)
        monkeypatch.setattr(h.os, "open", lambda *a, **k: 99)
        monkeypatch.setattr(h.os, "close", lambda fd: None)
        # The device is opened O_NONBLOCK and waited on with select(); a
        # fake fd that is always writable keeps the drain loop going.
        monkeypatch.setattr(h.select, "select",
                            lambda r, w, x, timeout: ([], list(w), []))
        n = h._write_device("/tmp/dev", b"abcdef")
        assert n == 6
        # each write is handed the not-yet-written remainder
        assert chunks == [b"abcdef", b"cdef", b"ef"]

    def test_regular_file_is_truncated_before_writing(self, tmp_path):
        sink = tmp_path / "capture.bin"
        sink.write_bytes(b"")
        h._write_device(str(sink), b"a much longer first receipt")
        h._write_device(str(sink), b"short")
        assert sink.read_bytes() == b"short"

    def test_stalled_device_times_out_instead_of_wedging_the_worker(
            self, monkeypatch):
        # A device that accepts the open but never becomes writable used to
        # block the single print worker forever. The write now has a
        # deadline and raises ETIMEDOUT instead.
        seen = {}
        monkeypatch.setattr(h.os, "open",
                            lambda path, flags, *a, **k:
                            seen.update(flags=flags) or 99)
        monkeypatch.setattr(h.os, "close", lambda fd: None)
        monkeypatch.setattr(h.select, "select", lambda *a, **k: ([], [], []))
        clock = iter([0.0, 0.0, h.DEVICE_WRITE_TIMEOUT + 1])
        monkeypatch.setattr(h.time, "monotonic", lambda: next(clock))
        with pytest.raises(OSError) as exc:
            h._write_device("/tmp/dev", b"abc")
        assert exc.value.errno == errno.ETIMEDOUT
        assert seen["flags"] & os.O_NONBLOCK


# ------------------------------------------------------------- pdf_to_escpos

class TestPdfToEscpos:
    @staticmethod
    def fake_gs(monkeypatch, pbm, returncode=0):
        """Stub subprocess.run (ghostscript); records the gs command line."""
        calls = []

        def run(cmd, *a, **k):
            calls.append(cmd)
            if returncode != 0:
                raise subprocess.CalledProcessError(returncode, "gs",
                                                    b"", b"cups filter gone")
            return types.SimpleNamespace(returncode=0, stdout=pbm, stderr=b"")

        monkeypatch.setattr(h.subprocess, "run", run)
        return calls

    def test_raster_height_sized_from_page(self, monkeypatch):
        calls = self.fake_gs(monkeypatch, b"P4\n8 1\n\x80")
        out = h.pdf_to_escpos("/tmp/x.pdf", escpos.EscposSettings(),
                              page_height_pt=72)
        # 72 pt at 203 dpi = 203 lines, +4 safety -> 207
        assert f"-g{h.RASTER_WIDTH_PX}x{72 * h.RASTER_DPI_Y // 72 + 4}" in calls[0]
        assert out.startswith(b"\x1b@")
        assert escpos.RASTER_START in out

    def test_raster_height_capped_at_limit(self, monkeypatch):
        calls = self.fake_gs(monkeypatch, b"P4\n8 1\n\x80")
        h.pdf_to_escpos("/tmp/x.pdf", escpos.EscposSettings(),
                        page_height_pt=99999)
        assert f"-g{h.RASTER_WIDTH_PX}x{h.RASTER_HEIGHT_PX}" in calls[0]

    def test_without_page_height_uses_default(self, monkeypatch):
        calls = self.fake_gs(monkeypatch, b"P4\n8 1\n\x80")
        h.pdf_to_escpos("/tmp/x.pdf", escpos.EscposSettings())
        assert f"-g{h.RASTER_WIDTH_PX}x{h.RASTER_HEIGHT_PX}" in calls[0]

    def test_gs_failure_becomes_runtime_error(self, monkeypatch):
        self.fake_gs(monkeypatch, b"", returncode=1)
        with pytest.raises(RuntimeError, match="gs failed rc=1"):
            h.pdf_to_escpos("/tmp/x.pdf", escpos.EscposSettings())

    def test_gs_call_is_time_bounded(self, monkeypatch):
        seen = {}

        def run(cmd, *a, **k):
            seen.update(k)
            raise subprocess.TimeoutExpired(cmd, k.get("timeout"))

        monkeypatch.setattr(h.subprocess, "run", run)
        with pytest.raises(RuntimeError, match="gs timed out"):
            h.pdf_to_escpos("/tmp/x.pdf", escpos.EscposSettings())
        assert seen["timeout"] == h.GS_TIMEOUT


# --------------------------------------------------------------- on_connect

class TestOnConnect:
    def test_success_subscribes_and_starts_availability(self, monkeypatch):
        monkeypatch.setattr(h, "AVAILABILITY_THREAD", None)
        spawned = []

        def fake_thread(client):
            spawned.append(client)
            return types.SimpleNamespace(is_alive=lambda: False)

        monkeypatch.setattr(h, "publish_availability", fake_thread)
        client = FakeClient()
        h.on_connect(client, None, None, 0)
        assert client.subscriptions == [(("printer/commands",), {"qos": 1})]
        # CONNACK alone must not report the handler as live: the broker has
        # not yet confirmed the command subscription.
        assert spawned == []
        grant_subscription(client)
        assert spawned == [client]

    def test_reconnect_does_not_spawn_second_thread(self, monkeypatch):
        alive = types.SimpleNamespace(is_alive=lambda: True)
        monkeypatch.setattr(h, "AVAILABILITY_THREAD", alive)
        monkeypatch.setattr(
            h, "publish_availability",
            lambda client: pytest.fail("thread spawned twice"))
        client = FakeClient()
        h.on_connect(client, None, None, 0)
        grant_subscription(client)
        h.on_connect(client, None, None, 0)
        grant_subscription(client)
        assert len(client.subscriptions) == 2   # resubscribed, but no thread

    def test_failure_does_not_subscribe(self):
        client = FakeClient()
        h.on_connect(client, None, None, 4)
        assert client.subscriptions == []


class TestSubscriptionResult:
    """A denied command topic must never look like a working printer."""

    def test_refused_suback_stays_offline(self, monkeypatch, capsys):
        published = []
        client = FakeClient()
        client.publish = lambda *a, **k: published.append((a, k))
        monkeypatch.setattr(
            h, "publish_availability",
            lambda c: pytest.fail("poller started while the subscription is denied"))
        h.on_connect(client, None, None, 0)
        h.on_subscribe(client, None, client.mid, (0x80,))
        assert h.SUBSCRIPTION_REFUSED is True
        assert (("printer/availability", "offline"),
                {"qos": 1, "retain": True}) in published
        assert "refused the subscription" in capsys.readouterr().out

    def test_refused_suback_publishes_no_discovery(self, monkeypatch):
        published = []
        client = FakeClient()
        client.publish = lambda *a, **k: published.append(a)
        h.on_connect(client, None, None, 0)
        h.on_subscribe(client, None, client.mid, (0x80,))
        assert not any(a[0].startswith(h.HA_DISCOVERY_PREFIX + "/")
                       for a in published)

    def test_empty_suback_is_treated_as_refused(self):
        client = FakeClient()
        h.on_connect(client, None, None, 0)
        h.on_subscribe(client, None, client.mid, ())
        assert h.SUBSCRIPTION_REFUSED is True

    def test_stale_suback_is_ignored(self):
        client = FakeClient(mid=7)
        h.on_connect(client, None, None, 0)
        h.on_subscribe(client, None, 8, (1,))
        assert h._PENDING_SUBSCRIBE_MID == 7
        assert h.SUBSCRIPTION_REFUSED is False

    def test_subscribe_client_error_reports_offline(self, capsys):
        client = FakeClient(subscribe_result=(4, None))
        h.on_connect(client, None, None, 0)
        assert h.SUBSCRIPTION_REFUSED is True
        assert h._PENDING_SUBSCRIBE_MID is None
        assert "refused the subscription" in capsys.readouterr().out

    def test_subscribe_exception_reports_offline(self, capsys):
        client = FakeClient()

        def broken(*args, **kwargs):
            raise OSError("no route")

        client.subscribe = broken
        h.on_connect(client, None, None, 0)
        assert h.SUBSCRIPTION_REFUSED is True
        assert "no route" in capsys.readouterr().out


class TestSubscriptionRetry:
    """A refused subscription is retried on the live connection.

    A SUBACK 0x80 does not make paho reconnect, so without this the printer
    stayed offline after the broker ACL was fixed until a restart.
    """

    def test_retry_resubscribes_and_grant_clears_the_flag(self, monkeypatch):
        monkeypatch.setattr(h, "SUBSCRIPTION_REFUSED", True)
        monkeypatch.setattr(
            h, "publish_availability",
            lambda client: types.SimpleNamespace(is_alive=lambda: False))
        client = FakeClient(mid=9)
        assert h._subscription_retry(client) is True
        assert client.subscriptions == [(("printer/commands",), {"qos": 1})]
        grant_subscription(client)
        assert h.SUBSCRIPTION_REFUSED is False

    def test_refused_subscription_starts_the_retry_loop(
            self, monkeypatch, capsys):
        started = []
        monkeypatch.setattr(h, "_start_subscription_retry",
                            lambda client: started.append(client))
        client = FakeClient()
        h.on_connect(client, None, None, 0)
        h.on_subscribe(client, None, client.mid, (0x80,))
        assert started == [client]
        assert "retrying" in capsys.readouterr().out

    def test_retry_waits_for_a_reconnect_when_not_connected(self):
        client = FakeClient()
        client.is_connected = lambda: False
        assert h._subscription_retry(client) is False
        assert client.subscriptions == []

    def test_pending_subscribe_is_not_sent_twice(self, monkeypatch):
        monkeypatch.setattr(h, "_PENDING_SUBSCRIBE_MID", 5)
        client = FakeClient()
        assert h._subscription_retry(client) is False
        assert client.subscriptions == []


class TestAnnounceOnGrantedSubscription:
    """The boot receipt belongs after SUBACK, once per process."""

    def _record_announce(self, monkeypatch):
        calls = []
        monkeypatch.setattr(h, "ANNOUNCED", False)
        monkeypatch.setattr(h, "announce_online",
                            lambda *a, **k: calls.append(1))
        return calls

    def test_refused_connack_does_not_announce(self, monkeypatch):
        calls = self._record_announce(monkeypatch)
        h.on_connect(FakeClient(), None, None, 5)
        assert calls == []

    def test_connack_alone_does_not_announce(self, monkeypatch):
        calls = self._record_announce(monkeypatch)
        client = FakeClient()
        h.on_connect(client, None, None, 0)
        assert calls == []
        grant_subscription(client)
        assert calls == [1]

    def test_refused_suback_does_not_announce(self, monkeypatch):
        calls = self._record_announce(monkeypatch)
        client = FakeClient()
        h.on_connect(client, None, None, 0)
        h.on_subscribe(client, None, client.mid, (0x80,))
        assert calls == []

    def test_announce_is_once_per_process(self, monkeypatch):
        calls = self._record_announce(monkeypatch)
        client = FakeClient()
        for _ in range(2):          # a reconnect resubscribes, no second receipt
            h.on_connect(client, None, None, 0)
            grant_subscription(client)
        assert calls == [1]


class TestOnConnectAvailability:
    def test_publishes_online_immediately(self, monkeypatch):
        published = []
        client = FakeClient()
        client.publish = lambda *a, **k: published.append((a, k))
        monkeypatch.setattr(h, "AVAILABILITY_THREAD",
                            types.SimpleNamespace(is_alive=lambda: True))
        monkeypatch.setattr(h, "LAST_AVAILABILITY", "online")
        monkeypatch.setattr(h, "probe_printer_device", lambda path=None: True)
        h.on_connect(client, None, None, 0)
        grant_subscription(client)
        assert (("printer/availability", "online"),
                {"qos": 1, "retain": True}) in published

    def test_granted_subscription_recomputes_a_stale_offline(
            self, monkeypatch):
        # A refused subscription left LAST_AVAILABILITY at "offline"; after
        # the ACL is fixed the grant must publish the live state, not that
        # stale value (which stayed retained until the next 60s poll).
        published = []
        client = FakeClient()
        client.publish = lambda *a, **k: published.append((a, k))
        monkeypatch.setattr(h, "AVAILABILITY_THREAD",
                            types.SimpleNamespace(is_alive=lambda: True))
        monkeypatch.setattr(h, "probe_printer_device", lambda path=None: True)
        h.on_connect(client, None, None, 0)
        monkeypatch.setattr(h, "LAST_AVAILABILITY", "offline")
        grant_subscription(client)
        assert (("printer/availability", "online"),
                {"qos": 1, "retain": True}) in published

    def test_no_publish_after_shutdown(self, monkeypatch):
        published = []
        client = FakeClient()
        client.publish = lambda *a, **k: published.append(a)
        monkeypatch.setattr(h, "AVAILABILITY_THREAD",
                            types.SimpleNamespace(is_alive=lambda: True))
        h.SHUTDOWN.set()
        try:
            h.on_connect(client, None, None, 0)
            grant_subscription(client)
        finally:
            h.SHUTDOWN.clear()
        assert not any(a[0] == "printer/availability" for a in published)


class TestConnectWithRetry:
    def test_retries_with_doubling_backoff_until_connected(self):
        attempts, waits = [], []

        class C:
            def connect(self, host, port, keepalive):
                attempts.append((host, port, keepalive))
                if len(attempts) < 4:
                    raise ConnectionRefusedError("down")

        assert h.connect_with_retry(C(), "b", 1883, 60,
                                    stop=threading.Event(),
                                    sleep=waits.append) is True
        assert len(attempts) == 4
        assert waits == [1.0, 2.0, 4.0]

    def test_backoff_is_capped(self):
        waits = []

        class C:
            n = 0

            def connect(self, *a):
                C.n += 1
                if C.n < 10:
                    raise OSError("down")

        h.connect_with_retry(C(), "b", 1, stop=threading.Event(),
                             sleep=waits.append)
        assert max(waits) == h.CONNECT_BACKOFF_MAX

    def test_shutdown_stops_retrying(self):
        stop = threading.Event()

        class C:
            def connect(self, *a):
                raise OSError("down")

        assert h.connect_with_retry(C(), "b", 1, stop=stop,
                                    sleep=lambda d: stop.set()) is False

    def test_stop_during_connect_is_not_reported_as_connected(self):
        # SIGTERM can land while the CONNACK is in flight; returning True
        # would send the main loop into the network loop for a dead session.
        stop = threading.Event()
        events = []

        class C:
            def connect(self, *args):
                stop.set()

            def disconnect(self):
                events.append("disconnect")

        assert h.connect_with_retry(C(), "b", 1, stop=stop,
                                    sleep=lambda d: None) is False
        assert events == ["disconnect"]

    def test_reload_during_connect_is_not_reported_as_connected(self):
        reload_event = threading.Event()
        events = []

        class C:
            def connect(self, *args):
                reload_event.set()

            def disconnect(self):
                events.append("disconnect")

        assert h.connect_with_retry(C(), "b", 1, stop=threading.Event(),
                                    reload_event=reload_event,
                                    sleep=lambda d: None) is False
        assert events == ["disconnect"]

    def test_reload_mid_retry_dials_the_new_broker_with_new_credentials(self):
        # A broker/login change saved from the panel while the broker is down
        # must take effect on the next attempt: target() is re-read, prepare()
        # re-applies login/TLS/will, and the reload_event stops the backoff.
        reload_event = threading.Event()
        state = {"host": "old-host", "port": 1883}
        dialed, prepared = [], []

        class C:
            def connect(self, host, port, keepalive):
                dialed.append((host, port))
                if host == "old-host":
                    state.update(host="new-host", port=8883)
                    reload_event.set()
                    raise ConnectionRefusedError("broker is down")

        def target():
            return state["host"], state["port"]

        def prepare():
            prepared.append(target())

        # first call: dials the old broker, notices the reload, gives up
        assert h.connect_with_retry(
            C(), "ignored", 1, stop=threading.Event(),
            reload_event=reload_event, target=target,
            prepare=prepare) is False
        assert dialed == [("old-host", 1883)]
        assert prepared == [("old-host", 1883)]

        # the caller clears the event and retries; the very next attempt uses
        # the values the panel just saved
        reload_event.clear()
        assert h.connect_with_retry(
            C(), "ignored", 1, stop=threading.Event(),
            reload_event=reload_event, target=target,
            prepare=prepare) is True
        assert dialed[-1] == ("new-host", 8883)
        assert prepared[-1] == ("new-host", 8883)


# ---------------------------------------------------- DLE-EOT paper query
# query_paper is device-bound (os.open + select on PRINTER_DEVICE), so it is
# pinned at the wire level only: the request must be DLE EOT 4.
class TestPaperQuery:
    def test_query_bytes_are_dle_eot_4(self):
        assert h.PAPER_QUERY == b"\x10\x04\x04"
        assert h.POLL_TIMEOUT <= 0.5    # realtime request, short select wait

    def test_regular_file_device_is_left_untouched(self, tmp_path, monkeypatch):
        # The documented /tmp smoke-test sink is a regular file. Writing DLE
        # EOT there used to overwrite the captured receipt, and reading the
        # file back decoded those bytes as sensor status - publishing a
        # made-up paper state for a "printer" that has no sensors.
        sink = tmp_path / "receipt.bin"
        sink.write_bytes(b"captured receipt bytes")
        monkeypatch.setattr(h, "printer_device", str(sink))
        assert h.query_paper() is None
        assert sink.read_bytes() == b"captured receipt bytes"

    def test_missing_device_errno_is_logged_and_throttled(
            self, monkeypatch, capsys):
        real_stat = os.stat

        def char_stat(path):
            return real_stat("/dev/null")

        def fail_open(path, flags):
            raise OSError(errno.ENODEV, "No such device")

        monkeypatch.setattr(h, "printer_device", "/dev/lp-enodev-test")
        monkeypatch.setattr(h.os, "stat", char_stat)
        monkeypatch.setattr(h.os, "open", fail_open)
        assert h.query_paper() is None
        assert h.query_paper() is None
        out = capsys.readouterr().out
        assert out.count("Paper status query failed") == 1
        assert "ENODEV" in out

    def test_character_device_is_still_queried(self, monkeypatch):
        written = []
        real_write = os.write
        monkeypatch.setattr(h, "printer_device", "/dev/null")
        monkeypatch.setattr(
            h.os, "write",
            lambda fd, data: (written.append(data), real_write(fd, data))[1])
        assert h.query_paper() is None     # /dev/null never answers
        assert written == [h.PAPER_QUERY]  # but the DLE EOT was sent


# ---------------------------------------------------------------- generate_pdf

class TestGeneratePdf:
    LINE_HEIGHT = 12            # points, hardcoded in generate_pdf
    MARGIN = 5                  # mm, hardcoded in generate_pdf

    def test_short_page_hits_height_floor(self, tmp_path):
        pdf = tmp_path / "short.pdf"
        page_height = h.generate_pdf("T", "hi", str(pdf))
        assert pdf.exists() and pdf.stat().st_size > 0
        assert page_height == pytest.approx(48 * h.mm + 1)

    def test_page_width_follows_the_print_area(self, tmp_path, monkeypatch):
        # 80 mm paper prints 72 mm; the page must not be laid out to the roll
        # width or the right margin lands outside the raster. The height is
        # capped at the raster, so inspect the pagesize rather than the return.
        monkeypatch.setattr(h.escpos, "PRINT_AREA_MM", 72)
        sizes = []

        class RecordingCanvas:
            def __init__(self, path, pagesize):
                sizes.append(pagesize)

            def setFont(self, *a, **k):
                pass

            def drawString(self, *a, **k):
                pass

            def line(self, *a, **k):
                pass

            def save(self):
                pass

        monkeypatch.setattr(h.canvas, "Canvas", RecordingCanvas)
        h.generate_pdf("T", "hi", str(tmp_path / "w.pdf"))
        assert sizes[0][0] == pytest.approx(72 * h.mm)
        cap_pt = max(0, h.RASTER_HEIGHT_PX - 4) * 72 / h.RASTER_DPI_Y
        assert sizes[0][1] <= cap_pt

    def test_line_count_drives_height(self, tmp_path):
        pdf = tmp_path / "lines.pdf"
        # Nine wrapped lines plus title/footer stay under the raster cap, so
        # the page height still follows the content.
        message = "\n".join(["abcdefghij"] * 9)
        page_height = h.generate_pdf("T", message, str(pdf))
        # title + footer add two lines beyond the message itself
        assert page_height == pytest.approx(
            self.MARGIN * h.mm + (9 + 2) * self.LINE_HEIGHT)

    def test_blank_lines_kept_as_vertical_gaps(self, tmp_path):
        pdf_a = tmp_path / "a.pdf"
        pdf_b = tmp_path / "b.pdf"
        solid = "\n".join(["abcdefghij"] * 10)          # 10 text lines
        gapped = "\n".join(["abcdefghij", ""] * 5)      # 5 text + 5 blank
        height_solid = h.generate_pdf("T", solid, str(pdf_a))
        height_gapped = h.generate_pdf("T", gapped, str(pdf_b))
        assert height_gapped == pytest.approx(height_solid)

    def test_overlong_word_is_hard_broken_to_content_width(self, tmp_path):
        content_width = (48 - 2 * self.MARGIN) * h.mm
        word = "W" * 60
        chunks = h.break_word(word, content_width)
        assert "".join(chunks) == word and len(chunks) > 1
        assert all(h.pdfmetrics.stringWidth(c, "Helvetica", 10)
                   <= content_width for c in chunks)
        # and generate_pdf allots one line per chunk
        height = h.generate_pdf("T", word, str(tmp_path / "w.pdf"))
        expect = self.MARGIN * h.mm + (len(chunks) + 2) * self.LINE_HEIGHT
        assert height == pytest.approx(max(expect, 48 * h.mm + 1))

    def test_long_paragraph_wraps_into_more_lines(self, tmp_path):
        pdf = tmp_path / "wrap.pdf"
        page_height = h.generate_pdf(
            "T", " ".join(["abcdefghij"] * 40), str(pdf))
        # 40 words cannot fit on one line at the fixed 48 mm page width
        assert page_height > self.MARGIN * h.mm + 3 * self.LINE_HEIGHT

    def test_height_grows_monotonically_with_content(self, tmp_path):
        pdf = tmp_path / "m.pdf"
        heights = [h.generate_pdf("T", " ".join(["w"] * n), str(pdf))
                   for n in (1, 150, 800)]
        assert heights[0] < heights[1] <= heights[2]

    def test_long_title_is_truncated_to_the_printable_width(self, tmp_path,
                                                            monkeypatch):
        # drawString does not clip and the raster is exactly the page width,
        # so an uncut title would run off the paper.
        drawn = []
        monkeypatch.setattr(
            h.canvas.Canvas, "drawString",
            lambda self, x, y, text, *a, **k: drawn.append((x, text)))
        content_width = (48 - 2 * self.MARGIN) * h.mm
        h.generate_pdf("W" * 300, "hi", str(tmp_path / "t.pdf"))
        title_x, title_text = drawn[0]
        assert title_x == pytest.approx(self.MARGIN * h.mm)
        assert title_text.endswith("...")
        assert h.pdfmetrics.stringWidth(title_text, "Helvetica-Bold", 12) \
            <= content_width

    def test_short_title_is_drawn_unchanged(self, tmp_path, monkeypatch):
        drawn = []
        monkeypatch.setattr(
            h.canvas.Canvas, "drawString",
            lambda self, x, y, text, *a, **k: drawn.append(text))
        h.generate_pdf("Receipt", "hi", str(tmp_path / "t.pdf"))
        assert drawn[0] == "Receipt"


# ------------------------------------------------------------------ shutdown

class RecordingClient:
    """Records the order of publish/disconnect calls and the calling thread."""

    def __init__(self, publish_error=None):
        self.events = []
        self.threads = []
        self.publish_error = publish_error

    def publish(self, topic, payload, qos=0, retain=False):
        self.events.append(("publish", topic, payload, qos, retain))
        self.threads.append(threading.current_thread())
        client = self

        class Info:
            def wait_for_publish(self, timeout=None):
                client.events.append(("wait", timeout))
                if client.publish_error:
                    raise client.publish_error

        return Info()

    def disconnect(self):
        self.events.append(("disconnect",))
        self.threads.append(threading.current_thread())


@pytest.fixture
def shutdown_state():
    h.SHUTDOWN.clear()
    yield
    h.SHUTDOWN.clear()


class TestGracefulShutdown:
    def test_offline_published_and_awaited_before_disconnect(self, shutdown_state):
        c = RecordingClient()
        h.graceful_shutdown(c)
        assert c.events == [
            ("publish", h.availability_topic, "offline", 1, True),
            ("wait", 2),
            ("disconnect",),
        ]

    def test_disconnect_still_happens_if_publish_fails(self, shutdown_state, capsys):
        c = RecordingClient(publish_error=RuntimeError("not connected"))
        h.graceful_shutdown(c)
        assert c.events[-1] == ("disconnect",)
        assert "Could not publish offline" in capsys.readouterr().out

    def test_only_availability_topic_is_touched(self, shutdown_state):
        c = RecordingClient()
        h.graceful_shutdown(c)
        topics = {e[1] for e in c.events if e[0] == "publish"}
        assert topics == {h.availability_topic}

    def test_poller_does_not_republish_online_after_shutdown(
            self, shutdown_state, monkeypatch):
        h.SHUTDOWN.set()
        c = RecordingClient()
        monkeypatch.setattr(h.subprocess, "run", lambda *a, **k: types.SimpleNamespace(
            returncode=0, stdout="printer P is idle", stderr=""))
        monkeypatch.setattr(h, "query_paper", lambda: None)
        t = h.publish_availability(c, interval=0.01)
        t.join(2)
        assert not t.is_alive()
        assert c.events == []

    def test_signal_handler_only_sets_event_work_runs_on_helper_thread(
            self, shutdown_state, monkeypatch):
        installed = {}
        monkeypatch.setattr(h.signal, "signal",
                            lambda sig, fn: installed.setdefault(sig, fn))
        c = RecordingClient()
        stop = h.install_term_handler(c)
        handler = installed[h.signal.SIGTERM]

        handler(h.signal.SIGTERM, None)           # as the main thread would
        deadline = time.time() + 5
        while ("disconnect",) not in c.events and time.time() < deadline:
            time.sleep(0.01)
        assert stop.is_set()
        assert c.events[0][0] == "publish"
        assert c.events[-1] == ("disconnect",)
        assert threading.current_thread() not in c.threads


# ---------------------------------------------------------- audit additions

class TestGeneratePdfLineCap:
    def test_huge_message_makes_a_bounded_page(self, tmp_path):
        height = h.generate_pdf("T", "\n" * 60000, str(tmp_path / "big.pdf"))
        # The page is never taller than the raster: ghostscript would anchor
        # an oversized page at the bottom and clip the title off the top.
        cap_pt = max(0, h.RASTER_HEIGHT_PX - 4) * 72 / h.RASTER_DPI_Y
        assert height <= cap_pt
        assert height >= 48 * h.mm + 1

    def test_64k_message_stops_wrapping_at_the_line_cap(self, tmp_path,
                                                       monkeypatch):
        calls = []
        real_split = h.simpleSplit

        def counting_split(text, font, size, width):
            calls.append(1)
            return real_split(text, font, size, width)

        monkeypatch.setattr(h, "simpleSplit", counting_split)
        message = "\n".join(["x"] * 30000)          # ~60 KB of short lines
        start = time.monotonic()
        h.generate_pdf("T", message, str(tmp_path / "big.pdf"))
        assert time.monotonic() - start < 1.0
        max_lines = (int(h.RASTER_HEIGHT_PX * 72
                         / h.RASTER_DPI_Y / 12) + 4)
        assert len(calls) <= max_lines + 1

    def test_long_message_keeps_the_title_and_first_lines(
            self, tmp_path, monkeypatch):
        # Overlong receipts drop lines from the BOTTOM. The old geometry made
        # an oversized page, which gs clipped at the top, losing the title.
        drawn = []
        monkeypatch.setattr(
            h.canvas.Canvas, "drawString",
            lambda self, x, y, text, *a, **k: drawn.append(text))
        message = "\n".join(f"line{i}" for i in range(100))
        h.generate_pdf("Title", message, str(tmp_path / "long.pdf"))
        assert drawn[0] == "Title"
        assert drawn[1] == "line0"
        assert drawn[-1] != "line99"

    def test_truncation_is_still_warned(self, tmp_path, capsys, monkeypatch):
        monkeypatch.setattr(h.subprocess, "run", lambda *a, **k: types.SimpleNamespace(
            stdout=escpos.selftest_pbm(), returncode=0))
        pdf = tmp_path / "t.pdf"
        height = h.generate_pdf("T", "\n".join(["x"] * 500), str(pdf))
        out = capsys.readouterr().out
        assert "dropping the last" in out and "from the bottom" in out
        h.pdf_to_escpos(str(pdf), escpos.EscposSettings(), height)
        # The page already fits the raster, so the gs-side cap must not fire.
        assert "capped to RASTER_HEIGHT_PX" not in capsys.readouterr().out


class TestRejectedMessagesPublished:
    @pytest.fixture
    def events(self, monkeypatch):
        seen = []
        h.shutdown_worker()
        monkeypatch.setattr(h, "report_event",
                            lambda *a: seen.append(a))
        yield seen
        h.shutdown_worker()

    @pytest.mark.parametrize("raw,detail", [
        (b"{not json", "not valid JSON"),
        (b"[1, 2]", "not a JSON object"),
        (b'"text"', "not a JSON object"),
        (b'{"title": "T"}', "missing printer_name"),
    ])
    def test_rejection_is_reported_and_counted(self, events, raw, detail):
        h.on_message(None, None, FakeMsg(raw))
        assert len(events) == 1
        kind, label, text, dropped, failed = events[0]
        assert kind == "failed" and detail in text
        assert failed == 1 and dropped == 0

    def test_message_body_not_published(self, events):
        h.on_message(None, None, FakeMsg(b'{"message": "SECRET-BODY"}'))
        assert "SECRET-BODY" not in repr(events)

    def test_title_newlines_collapsed(self, events, monkeypatch):
        jobs = []
        monkeypatch.setattr(h, "print_job", lambda t, m: jobs.append(t))
        h.on_message(None, None, FakeMsg(
            b'{"printer_name": "P", "title": "a\\nb\\tc", "message": "m"}'))
        h.flush_jobs()
        assert jobs == ["a b c"]


class TestOversizedPayload:
    @pytest.fixture
    def events(self, monkeypatch):
        seen = []
        h.shutdown_worker()
        monkeypatch.setattr(h, "report_event",
                            lambda *a: seen.append(a))
        yield seen
        h.shutdown_worker()

    def test_rejected_before_decode_and_json_parse(self, events, monkeypatch):
        class HugePayload(bytes):
            def __len__(self):
                return h.MAX_PAYLOAD_BYTES + 1

            def decode(self, *a, **k):
                pytest.fail("oversized payload was decoded")

        monkeypatch.setattr(h.json, "loads",
                            lambda *a, **k: pytest.fail(
                                "oversized payload was parsed"))
        h.on_message(None, None, FakeMsg(HugePayload(b"x")))
        assert len(events) == 1
        kind, label, detail, dropped, failed = events[0]
        assert kind == "failed" and failed == 1 and dropped == 0
        assert detail == f"payload exceeds {h.MAX_PAYLOAD_BYTES} bytes"

    def test_payload_is_queued_when_under_the_limit(self, events, monkeypatch):
        jobs = []
        monkeypatch.setattr(h, "print_job", lambda t, m: jobs.append((t, m)))
        body = json.dumps({"printer_name": "P", "title": "T",
                           "message": "m"}).encode()
        assert len(body) <= h.MAX_PAYLOAD_BYTES
        h.on_message(None, None, FakeMsg(body))
        h.flush_jobs()
        assert jobs == [("T", "m")] and events == []


class TestTopicTableIntegrity:
    def test_every_topic_key_maps_to_a_global(self):
        import settings_store
        assert set(h.TOPIC_GLOBALS) == set(settings_store.TOPIC_KEYS)
        for key, name in h.TOPIC_GLOBALS.items():
            assert getattr(h, name) == h._CONFIG[key]

    def test_reconnect_keys_cover_login_and_every_topic(self):
        import settings_store
        assert set(h.RECONNECT_KEYS) == (
            {"MQTT_BROKER", "MQTT_USERNAME", "MQTT_PASSWORD"}
            | set(settings_store.TOPIC_KEYS))


class TestNewMqttClient:
    def test_outbound_queue_is_bounded(self):
        pytest.importorskip("paho.mqtt.client")
        client = h.new_mqtt_client()
        # paho's default is 0 (unbounded): a stalled network thread would let
        # availability/counter publishes grow memory without limit.
        assert h.MAX_QUEUED_MESSAGES > 0
        assert client.max_queued_messages == h.MAX_QUEUED_MESSAGES


class TestRateLimit:
    def test_over_limit_dropped_and_reported(self):
        seen = []
        w = h.PrintWorker(100, reporter=lambda *a: seen.append(a),
                          max_per_minute=3)
        done = []
        for i in range(5):
            w.submit(lambda: done.append(1), label=f"j{i}")
        w.flush()
        assert len(done) == 3
        assert w.dropped == 2
        assert [e[0] for e in seen] == ["dropped", "dropped"]
        assert "rate limit" in repr(seen[0])
        w.stop(2)

    def test_window_slides(self, monkeypatch):
        now = [1000.0]
        monkeypatch.setattr(h.time, "monotonic", lambda: now[0])
        w = h.PrintWorker(100, max_per_minute=1)
        assert w.submit(lambda: None) is True
        assert w.submit(lambda: None) is False
        now[0] += 61
        assert w.submit(lambda: None) is True
        w.flush()
        w.stop(2)

    def test_zero_means_unlimited(self):
        w = h.PrintWorker(100, max_per_minute=0)
        assert all(w.submit(lambda: None) for _ in range(50))
        w.flush()
        w.stop(2)

    def test_full_queue_does_not_consume_a_rate_limit_slot(self, monkeypatch):
        # A job dropped because the queue was full never ran, so it must give
        # its rate-limit slot back; otherwise a burst would exhaust the next
        # minute's budget with jobs that were never accepted.
        now = [1000.0]
        monkeypatch.setattr(h.time, "monotonic", lambda: now[0])
        w = h.PrintWorker(1, max_per_minute=3)
        started, release = threading.Event(), threading.Event()
        try:
            assert w.submit(lambda: (started.set(), release.wait(10)))
            assert started.wait(5)                    # worker busy, queue empty
            assert w.submit(lambda: None) is True     # queue full now
            assert w.submit(lambda: None) is False    # dropped: queue full
            assert len(w._accepted) == 2              # its slot was given back
            release.set()
            w.flush()
            assert w.submit(lambda: None) is True     # budget still has a slot
            w.flush()
        finally:
            release.set()
            w.stop(2)


class TestStartupWarnings:
    def test_anonymous_warns(self):
        out = h.startup_warnings(user=None, pw=None, env={})
        assert any("without a username" in w for w in out)

    def test_credentials_present_no_anonymous_warning(self):
        out = h.startup_warnings(user="u", pw="p", env={"MQTT_TLS": "1"})
        assert out == []

    def test_placeholder_username_warns(self):
        out = h.startup_warnings(user="your-username", pw="p",
                                 env={"MQTT_TLS": "1"})
        assert any("placeholder" in w for w in out)

    def test_plain_mqtt_to_remote_broker_warns(self, monkeypatch):
        monkeypatch.setattr(h, "broker", "192.0.2.10")
        assert any("MQTT_TLS is off" in w
                   for w in h.startup_warnings("u", "p", env={}))

    def test_plain_mqtt_to_localhost_is_quiet(self, monkeypatch):
        monkeypatch.setattr(h, "broker", "localhost")
        assert h.startup_warnings("u", "p", env={}) == []


class TestBootReceipt:
    class FakeWorker:
        def __init__(self, accepted=True):
            self.accepted = accepted
            self.jobs = []

        def submit(self, job, label=""):
            self.jobs.append((job, label))
            return self.accepted

    def test_message_reports_printer_broker_and_topic(self, monkeypatch):
        monkeypatch.setattr(h, "printer_device", "/dev/usb/lp7")
        monkeypatch.setattr(h, "broker", "192.0.2.10")
        monkeypatch.setattr(h, "broker_port", 8883)
        monkeypatch.setattr(h, "topic", "kitchen/commands")
        title, message = h.online_receipt_message()
        assert title == "ReceiptMQTT online"
        assert "online" in message
        assert "Printer: /dev/usb/lp7" in message
        assert "Broker: 192.0.2.10:8883" in message
        assert "Topic: kitchen/commands" in message

    def test_announce_logs_and_queues_the_receipt(self, monkeypatch, capsys):
        monkeypatch.setattr(h, "BOOT_RECEIPT", True)
        monkeypatch.setattr(h, "printer_device", "/dev/usb/lp0")
        monkeypatch.setattr(h, "broker", "broker.local")
        monkeypatch.setattr(h, "topic", "printer/commands")
        printed = []
        monkeypatch.setattr(h, "print_job",
                            lambda title, message: printed.append((title, message)))
        worker = self.FakeWorker()
        assert h.announce_online(worker) is True
        assert len(worker.jobs) == 1
        job, label = worker.jobs[0]
        assert label == "ReceiptMQTT online"
        job()
        assert printed and printed[0][0] == "ReceiptMQTT online"
        assert "ReceiptMQTT online" in capsys.readouterr().out

    def test_disabled_prints_nothing(self, monkeypatch, capsys):
        monkeypatch.setattr(h, "BOOT_RECEIPT", False)
        worker = self.FakeWorker()
        assert h.announce_online(worker) is False
        assert worker.jobs == []
        assert "ReceiptMQTT online" in capsys.readouterr().out

    def test_full_queue_is_logged(self, monkeypatch, capsys):
        monkeypatch.setattr(h, "BOOT_RECEIPT", True)
        worker = self.FakeWorker(accepted=False)
        assert h.announce_online(worker) is False
        assert "not queued" in capsys.readouterr().out


class TestEnvRobustness:
    def test_empty_topic_env_uses_default(self, monkeypatch):
        import importlib
        monkeypatch.setenv("MQTT_TOPIC", "")
        monkeypatch.setenv("MQTT_AVAILABILITY_TOPIC", "")
        monkeypatch.setenv("RASTER_DPI_X", "junk")
        monkeypatch.setenv("PRINTER_DEVICE", "")
        monkeypatch.setenv("PAPER_DEVICE", "/dev/usb/lp7")
        try:
            m = importlib.reload(h)
            assert m.topic == "printer/commands"
            assert m.availability_topic == "printer/availability"
            assert m.RASTER_DPI_X == 203
            assert m.printer_device == "/dev/usb/lp7"
        finally:
            monkeypatch.undo()
            importlib.reload(h)

    def test_availability_topic_is_configurable(self, monkeypatch):
        # A second printer on the same broker needs its own retained
        # availability topic, or the two instances overwrite each other.
        import importlib
        monkeypatch.setenv("MQTT_AVAILABILITY_TOPIC", "kitchen/availability")
        try:
            m = importlib.reload(h)
            assert m.availability_topic == "kitchen/availability"
        finally:
            monkeypatch.undo()
            importlib.reload(h)

    def test_escpos_junk_value_logged(self, capsys):
        s = escpos.EscposSettings.from_env({"CUTTING": "yes"})
        assert s.cutting == 1
        assert "Ignoring invalid CUTTING" in capsys.readouterr().err


class TestPrinterDeviceProbe:
    def test_openable_device_is_online(self):
        if not os.path.exists("/dev/null"):
            pytest.skip("/dev/null not available")
        online, detail = h.printer_device_status("/dev/null")
        assert online is True and "open OK" in detail

    def test_missing_device_is_offline(self):
        online, detail = h.printer_device_status("/dev/definitely-not-here")
        assert online is False and "definitely-not-here" in detail

    def test_unconfigured_device_is_offline(self):
        assert h.printer_device_status("") == (False, "no PRINTER_DEVICE configured")

    def test_busy_device_counts_as_online(self, monkeypatch):
        # The paper poll and a print job both hold the node briefly; that is
        # online, not an outage.
        def busy(path, flags):
            raise OSError(errno.EBUSY, "Device busy")
        monkeypatch.setattr(h.os, "open", busy)
        assert h.printer_device_status("/dev/usb/lp1")[0] is True

    def test_permission_denied_is_offline_with_the_reason(self, monkeypatch,
                                                          capsys):
        def denied(path, flags):
            raise OSError(errno.EACCES, "Permission denied")
        monkeypatch.setattr(h.os, "open", denied)
        online, detail = h.printer_device_status("/dev/usb/lp1")
        assert online is False and "Permission denied" in detail
        # README promises "Printer device check failed" for a permissions
        # problem; suppressing EACCES made an actionable fault invisible.
        assert "Printer device check failed" in capsys.readouterr().out

    def test_unexpected_errno_is_logged_and_offline(self, monkeypatch, capsys):
        def broken(path, flags):
            raise OSError(errno.EIO, "Input/output error")
        monkeypatch.setattr(h.os, "open", broken)
        assert h.printer_device_status("/dev/usb/lp1")[0] is False
        assert "Printer device check failed" in capsys.readouterr().out


class TestPrintJobPaperSnapshot:
    """A paper-width change applies to the next job, never mid-job."""

    def test_width_change_between_pdf_and_raster_uses_one_snapshot(
            self, monkeypatch):
        monkeypatch.delenv("RASTER_WIDTH_PX", raising=False)
        seen = []

        def fake_generate(title, message, pdf_path, profile=None):
            seen.append(("pdf", profile))
            # The settings watcher switches the global profile while this
            # job is still running; the running job must not see it.
            escpos.apply_paper_width(80)
            return 100.0

        def fake_to_escpos(pdf_path, settings, page_height_pt=None,
                           profile=None, width_px=None):
            seen.append(("escpos", profile, width_px))
            return b"\x1b@\x1b@"

        monkeypatch.setattr(h, "generate_pdf", fake_generate)
        monkeypatch.setattr(h, "pdf_to_escpos", fake_to_escpos)
        monkeypatch.setattr(h, "send_raw_to_printer",
                            lambda data, device=None: len(data))
        try:
            escpos.apply_paper_width(48)
            h.print_job("Snapshot", "one")
            assert seen[0][1] is seen[1][1]
            assert seen[0][1].width_px == 384
            assert seen[1][2] == 384

            # The next job lays out, rasters and clamps at the new width.
            seen.clear()
            h.print_job("Snapshot", "two")
            assert seen[0][1].width_px == 576
            assert seen[1][1].width_px == 576
            assert seen[1][2] == 576
        finally:
            escpos.apply_paper_width(48)

    def test_raster_override_is_snapshotted_with_the_profile(self, monkeypatch):
        monkeypatch.setenv("RASTER_WIDTH_PX", "512")
        seen = []
        monkeypatch.setattr(
            h, "generate_pdf",
            lambda title, message, path, profile=None: seen.append(profile) or 1.0)
        monkeypatch.setattr(
            h, "pdf_to_escpos",
            lambda path, settings, h=None, profile=None, width_px=None:
                seen.append(width_px) or b"\x1b@")
        monkeypatch.setattr(h, "send_raw_to_printer",
                            lambda data, device=None: len(data))
        h.print_job("Override", "x")
        assert seen[1] == 512


class TestPrintJobDeviceSnapshot:
    """A printer-device change applies to the next job, never mid-job."""

    def test_device_is_captured_before_rendering(self, monkeypatch):
        calls = []

        def fake_to_escpos(*args, **kwargs):
            # The settings watcher switches the global device while this job
            # is still rendering; the running job must still write to the
            # device it started with.
            h.printer_device = "/dev/new"
            return b"\x1b@"

        monkeypatch.setattr(h, "printer_device", "/dev/original")
        monkeypatch.setattr(h, "generate_pdf",
                            lambda *a, **k: 100.0)
        monkeypatch.setattr(h, "pdf_to_escpos", fake_to_escpos)
        monkeypatch.setattr(h, "send_raw_to_printer",
                            lambda data, device=None: calls.append(device))
        h.print_job("Snapshot", "one")
        assert calls == ["/dev/original"]


class TestRuntimeStatus:
    def test_writes_live_state_next_to_the_settings(self, settings_file):
        h.write_runtime_status(availability="online", subscription_ok=True,
                               device_online=False)
        with open(settings_store.runtime_status_path(),
                  encoding="utf-8") as fh:
            data = json.load(fh)
        assert data["availability"] == "online"
        assert data["subscription_ok"] is True
        assert data["device_online"] is False
        assert isinstance(data["updated"], float)

    def test_missing_data_directory_is_left_alone(self, tmp_path,
                                                  monkeypatch, capsys):
        # The handler is not the process that creates the data volume; a
        # missing directory must not raise or be created here, but it must
        # say why /status stays without handler data (once, not every poll).
        missing = tmp_path / "not-mounted" / "settings.json"
        monkeypatch.setattr(settings_store, "SETTINGS_FILE", str(missing))
        h.write_runtime_status(availability="online")      # must not raise
        h.write_runtime_status(availability="online")
        assert not missing.parent.exists()
        out = capsys.readouterr().out
        assert out.count("Cannot write runtime status") == 1
        assert str(missing.parent) in out


class TestDisconnect:
    def test_on_disconnect_marks_the_panel_status_offline(
            self, settings_file, monkeypatch):
        # Losing the broker must show in /status at once, not at the next
        # 60s availability poll: without a callback the panel could keep
        # reporting mqtt_online while every publish was going nowhere.
        monkeypatch.setattr(h, "printer_device_status",
                            lambda path=None: (True, "probe"))
        h.write_runtime_status(availability="online", subscription_ok=True,
                               device_online=True)
        h.on_disconnect(None, None, 7)
        with open(settings_store.runtime_status_path(),
                  encoding="utf-8") as fh:
            data = json.load(fh)
        assert data["availability"] == "offline"
        assert data["subscription_ok"] is False
        assert data["device_online"] is True


class TestAvailabilityPoll:
    @pytest.fixture(autouse=True)
    def _setup(self, monkeypatch, settings_file):
        monkeypatch.setattr(h, "query_paper", lambda: None)
        h.SHUTDOWN.clear()
        yield
        h.SHUTDOWN.set()      # lets any poller thread exit
        time.sleep(0.05)
        h.SHUTDOWN.clear()

    def _first_publish(self, monkeypatch, online):
        monkeypatch.setattr(h, "printer_device_status",
                            lambda path=None: (online, "probe"))
        c = RecordingClient()
        h.publish_availability(c, interval=60)
        deadline = time.time() + 3
        while not c.events and time.time() < deadline:
            time.sleep(0.01)
        return c.events[0][2]

    def test_missing_device_node_is_offline(self, monkeypatch):
        assert self._first_publish(monkeypatch, False) == "offline"

    def test_present_device_node_is_online(self, monkeypatch):
        assert self._first_publish(monkeypatch, True) == "online"

    def test_refused_subscription_forces_offline(self, monkeypatch):
        # The device may open fine, but with the command topic denied the
        # printer cannot receive a job, so "online" would be false comfort.
        monkeypatch.setattr(h, "SUBSCRIPTION_REFUSED", True)
        assert self._first_publish(monkeypatch, True) == "offline"

    def test_broker_disconnected_reports_offline(self, monkeypatch):
        # The device probes fine, but a poll during an outage must not claim
        # the printer is available or the MQTT link is usable.
        monkeypatch.setattr(h, "printer_device_status",
                            lambda path=None: (True, "probe"))

        class Down(RecordingClient):
            def is_connected(self):
                return False

        c = Down()
        h.publish_availability(c, interval=60)
        path = settings_store.runtime_status_path()
        data = {}
        deadline = time.time() + 3
        while time.time() < deadline:
            try:
                with open(path, encoding="utf-8") as fh:
                    data = json.load(fh)
            except (OSError, ValueError):
                pass
            if data.get("subscription_ok") is False:
                break
            time.sleep(0.01)
        assert data["availability"] == "offline"
        assert data["subscription_ok"] is False
        assert c.events == []          # nothing is published while down

    def test_paper_loss_after_known_value_is_logged(
            self, monkeypatch, capsys):
        monkeypatch.setattr(h, "printer_device_status",
                            lambda path=None: (True, "probe"))
        results = [(True, False)]
        calls = []

        def query():
            calls.append(1)
            if len(calls) == 1:
                return results[0]
            return None

        monkeypatch.setattr(h, "query_paper", query)
        c = RecordingClient()
        h.publish_availability(c, interval=0.01)
        deadline = time.time() + 3
        while len(calls) < 2 and time.time() < deadline:
            time.sleep(0.01)
        deadline = time.time() + 3
        out = ""
        while time.time() < deadline:
            out += capsys.readouterr().out
            if "Paper status unavailable" in out:
                break
            time.sleep(0.01)
        assert "Paper status unavailable" in out
        assert "was ON" in out

    def test_publish_error_does_not_end_the_thread(self, monkeypatch, capsys):
        monkeypatch.setattr(h, "printer_device_status",
                            lambda path=None: (True, "probe"))
        attempts = []

        class Failing:
            def publish(self, *a, **k):
                attempts.append(1)
                raise ValueError("bad topic")

        t = h.publish_availability(Failing(), interval=0.01)
        deadline = time.time() + 3
        while len(attempts) < 3 and time.time() < deadline:
            time.sleep(0.01)
        assert len(attempts) >= 3 and t.is_alive()
        assert "Availability poll failed" in capsys.readouterr().out


class TestFloodStaysResponsive:
    def test_flood_of_huge_messages_is_bounded_and_fast(self, monkeypatch):
        """64K-newline messages: intake returns at once, the page is small,
        the queue and per-minute limits drop the excess and report it."""
        h.shutdown_worker()
        events = []
        monkeypatch.setattr(h, "report_event", lambda *a: events.append(a))
        monkeypatch.setattr(h, "MAX_JOBS_PER_MINUTE", 5)
        monkeypatch.setattr(h, "PRINT_QUEUE_SIZE", 3)
        heights = []

        def fake_pipeline(title, message):
            import os, tempfile
            fd, path = tempfile.mkstemp(suffix=".pdf")
            os.close(fd)
            try:
                heights.append(h.generate_pdf(title, message, path))
            finally:
                os.unlink(path)

        monkeypatch.setattr(h, "print_job", fake_pipeline)
        raw = json.dumps({"printer_name": "P",
                          "message": "\n" * 70000}).encode()
        start = time.time()
        for _ in range(50):
            h.on_message(None, None, FakeMsg(raw))
        assert time.time() - start < 5          # network thread not blocked
        h.flush_jobs()
        assert 1 <= len(heights) <= 5            # per-minute limit held
        cap_pt = h.RASTER_HEIGHT_PX * 72 / h.RASTER_DPI_Y
        assert all(x < cap_pt + 200 for x in heights)
        assert sum(1 for e in events if e[0] == "dropped") >= 45
        # worker still alive and accepting after the flood
        monkeypatch.setattr(h, "MAX_JOBS_PER_MINUTE", 0)
        h.shutdown_worker()
        h.on_message(None, None, FakeMsg(raw))
        h.flush_jobs()
        h.shutdown_worker()


# ---------------------------------------------------------- HA discovery

class TestDiscovery:
    def _messages(self, monkeypatch):
        monkeypatch.setattr(h, "topic", "kitchen/commands")
        monkeypatch.setattr(h, "HA_DISCOVERY_PREFIX", "homeassistant")
        return dict(h.discovery_messages())

    def test_every_published_value_has_an_entity(self, monkeypatch):
        messages = self._messages(monkeypatch)
        assert len(messages) == 6
        node = h.discovery_node()
        assert node == "kitchen_commands"
        for key in ("availability", "paper", "paper_low", "last_error",
                    "dropped_total", "failed_total"):
            assert any(t.endswith(f"/{key}/config") for t in messages)
        for payload in messages.values():
            assert payload["unique_id"].startswith(f"receiptmqtt_{node}_")
            assert payload["device"]["identifiers"] == [f"receiptmqtt_{node}"]

    def test_state_topics_match_the_app_topics(self, monkeypatch):
        messages = self._messages(monkeypatch)
        by_suffix = {t.rsplit("/", 2)[-2]: p for t, p in messages.items()}
        assert by_suffix["paper"]["state_topic"] == h.paper_topic
        assert by_suffix["paper_low"]["state_topic"] == h.paper_low_topic
        assert by_suffix["last_error"]["state_topic"] == h.last_error_topic
        assert by_suffix["dropped_total"]["state_topic"] == h.dropped_total_topic
        assert by_suffix["failed_total"]["state_topic"] == h.failed_total_topic
        assert by_suffix["availability"]["state_topic"] == h.availability_topic

    def test_availability_entity_can_report_offline(self, monkeypatch):
        messages = self._messages(monkeypatch)
        payload = next(p for t, p in messages.items()
                       if t.endswith("/availability/config"))
        # Using itself as availability would hide "offline" behind
        # Home Assistant's own "unavailable".
        assert "availability" not in payload
        assert payload["payload_on"] == "online"
        assert payload["payload_off"] == "offline"

    def test_connect_publishes_retained_configs(self, monkeypatch):
        published = []
        client = FakeClient()
        client.publish = lambda *a, **k: published.append((a, k))
        monkeypatch.setattr(h, "AVAILABILITY_THREAD",
                            types.SimpleNamespace(is_alive=lambda: True))
        h.on_connect(client, None, None, 0)
        grant_subscription(client)
        configs = [(a, k) for a, k in published
                   if a[0].startswith(h.HA_DISCOVERY_PREFIX + "/")]
        assert len(configs) == 6
        assert all(k.get("retain") is True for _a, k in configs)

    def test_discovery_can_be_disabled(self, monkeypatch):
        published = []
        client = FakeClient()
        client.publish = lambda *a, **k: published.append(a)
        monkeypatch.setattr(h, "HA_DISCOVERY", False)
        monkeypatch.setattr(h, "AVAILABILITY_THREAD",
                            types.SimpleNamespace(is_alive=lambda: True))
        h.on_connect(client, None, None, 0)
        grant_subscription(client)
        assert not any(a[0].startswith("homeassistant/") for a in published)


class TestSettingsReload:
    def test_panel_values_update_topic_and_paper(self, monkeypatch, tmp_path):
        import importlib
        path = tmp_path / "settings.json"
        monkeypatch.setattr(h.settings_store, "SETTINGS_FILE", str(path))
        for key in ("MQTT_TOPIC", "MQTT_AVAILABILITY_TOPIC", "PAPER_WIDTH_MM",
                    "PRINTER_DEVICE"):
            monkeypatch.delenv(key, raising=False)
        h.settings_store.save({"MQTT_TOPIC": "kitchen/commands",
                               "MQTT_AVAILABILITY_TOPIC": "kitchen/availability",
                               "PAPER_WIDTH_MM": "58",
                               "PRINTER_DEVICE": "/dev/usb/lp9"}, path)
        try:
            changed = h.apply_runtime_settings(env={})
            assert {"MQTT_TOPIC", "MQTT_AVAILABILITY_TOPIC", "PAPER_WIDTH_MM",
                    "PRINTER_DEVICE"} <= set(changed)
            assert h.topic == "kitchen/commands"
            assert h.availability_topic == "kitchen/availability"
            assert h.printer_device == "/dev/usb/lp9"
            assert escpos.PAPER_WIDTH_MM == 58
            assert h.discovery_node() == "kitchen_commands"
        finally:
            monkeypatch.undo()
            importlib.reload(h)

    def test_invalid_paper_width_env_falls_back_instead_of_crashing(
            self, monkeypatch):
        # README: "Any other value is ignored and 48 is used, with a line in
        # the log." An environment override is not validated by
        # settings_store, so the import path must guard it.
        import importlib
        monkeypatch.setenv("PAPER_WIDTH_MM", "57")
        try:
            importlib.reload(h)
            assert escpos.PAPER_WIDTH_MM == 48
        finally:
            monkeypatch.undo()
            importlib.reload(h)

    def test_environment_still_wins_on_reload(self, monkeypatch, tmp_path):
        import importlib
        path = tmp_path / "settings.json"
        monkeypatch.setattr(h.settings_store, "SETTINGS_FILE", str(path))
        h.settings_store.save({"MQTT_TOPIC": "panel/commands"}, path)
        try:
            h.apply_runtime_settings(env={"MQTT_TOPIC": "env/commands"})
            assert h.topic == "env/commands"
        finally:
            monkeypatch.undo()
            importlib.reload(h)

    def test_topic_change_clears_stale_retained_topics(self, monkeypatch,
                                                       tmp_path):
        import importlib
        path = tmp_path / "settings.json"
        monkeypatch.setattr(h.settings_store, "SETTINGS_FILE", str(path))
        monkeypatch.setattr(h, "topic", "printer/commands")
        monkeypatch.setattr(h, "availability_topic", "printer/availability")
        published = []

        class Client:
            def publish(self, topic, payload, qos=0, retain=False):
                published.append((topic, payload, retain))

        try:
            h.settings_store.save({"MQTT_TOPIC": "kitchen/commands",
                                   "MQTT_AVAILABILITY_TOPIC": "kitchen/availability"},
                                  path)
            h.apply_runtime_settings(env={}, client=Client())
            cleared = [t for t, payload, retain in published if retain]
            assert "printer/availability" in cleared
            assert "homeassistant/binary_sensor/receiptmqtt_printer_commands/paper/config" in cleared
            assert "homeassistant/sensor/receiptmqtt_printer_commands/last_error/config" in cleared
            assert all(payload == b"" for topic, payload, retain in published
                       if retain and "printer_commands" in topic)
        finally:
            monkeypatch.undo()
            importlib.reload(h)

    def test_stale_discovery_cleanup_failure_is_logged(
            self, monkeypatch, tmp_path, capsys):
        import importlib
        path = tmp_path / "settings.json"
        monkeypatch.setattr(h.settings_store, "SETTINGS_FILE", str(path))
        monkeypatch.setattr(h, "topic", "printer/commands")
        monkeypatch.setattr(h, "availability_topic", "printer/availability")

        class Info:
            rc = 4          # MQTT_ERR_NO_CONN

        class Client:
            def publish(self, topic, payload, qos=0, retain=False):
                return Info()

        try:
            h.settings_store.save({"MQTT_TOPIC": "kitchen/commands"}, path)
            h.apply_runtime_settings(env={}, client=Client())
            out = capsys.readouterr().out
            assert "Could not clear stale discovery topic" in out
            assert "error 4" in out
        finally:
            monkeypatch.undo()
            importlib.reload(h)

    @pytest.mark.parametrize("key,attr,previous,new", [
        ("MQTT_BROKER", "broker", "old-broker", "new-broker"),
        ("MQTT_USERNAME", "username", "old-user", "new-user"),
        ("MQTT_PASSWORD", "password", "old-pw", "new-pw"),
    ])
    def test_reconnect_change_turns_previous_availability_offline(
            self, monkeypatch, tmp_path, key, attr, previous, new):
        # The settings watcher disconnects cleanly after a broker/login
        # change, and a clean DISCONNECT drops the last will. Without an
        # explicit retained "offline" the old broker keeps saying "online".
        import importlib
        path = tmp_path / "settings.json"
        monkeypatch.setattr(h.settings_store, "SETTINGS_FILE", str(path))
        monkeypatch.setattr(h, "availability_topic", "printer/availability")
        monkeypatch.setattr(h, attr, previous)
        client = RecordingClient()
        try:
            changed = h.apply_runtime_settings(env={key: new}, client=client)
            assert key in changed
            offline = [event for event in client.events
                       if event[0] == "publish"
                       and event[1] == "printer/availability"]
            assert offline, client.events
            assert offline[0][2:] == ("offline", 1, True)
            # awaited, so it reaches the broker being left before DISCONNECT
            assert ("wait", 2) in client.events
        finally:
            monkeypatch.undo()
            importlib.reload(h)

    def test_node_id_can_be_pinned(self, monkeypatch):
        monkeypatch.setattr(h, "HA_NODE_ID", "receiptprinter2")
        monkeypatch.setattr(h, "topic", "kitchen/commands")
        assert h.discovery_node() == "receiptprinter2"
        assert h.discovery_node("office/commands") == "receiptprinter2"
        assert all("receiptmqtt_receiptprinter2/" in topic
                   for topic, _payload in h.discovery_messages())

    def test_pinned_node_does_not_clear_discovery_on_topic_change(
            self, monkeypatch, tmp_path):
        import importlib
        path = tmp_path / "settings.json"
        monkeypatch.setattr(h, "HA_NODE_ID", "receiptprinter2")
        monkeypatch.setattr(h, "topic", "kitchen/commands")
        monkeypatch.setattr(h.settings_store, "SETTINGS_FILE", str(path))
        published = []

        class Client:
            def publish(self, topic, payload, qos=0, retain=False):
                published.append(topic)

        try:
            h.settings_store.save({"MQTT_TOPIC": "office/commands"}, path)
            h.apply_runtime_settings(env={}, client=Client())
            assert h.topic == "office/commands"
            assert not any(t.startswith("homeassistant/") for t in published)
        finally:
            monkeypatch.undo()
            importlib.reload(h)

    def test_last_error_reports_kind_and_attributes(self, monkeypatch):
        messages = dict(h.discovery_messages())
        payload = next(p for t, p in messages.items()
                       if t.endswith("/last_error/config"))
        assert payload["value_template"] == "{{ value_json.kind }}"
        assert payload["json_attributes_topic"] == h.last_error_topic

    def test_one_prefix_changes_every_topic(self, monkeypatch):
        import importlib
        monkeypatch.setattr(h.settings_store, "SETTINGS_FILE", "/nonexistent/settings.json")
        for key in ("MQTT_TOPIC_PREFIX", "MQTT_TOPIC", "MQTT_PAPER_TOPIC"):
            monkeypatch.delenv(key, raising=False)
        try:
            changed = h.apply_runtime_settings(
                env={"MQTT_TOPIC_PREFIX": "receiptprinter2"})
            assert "MQTT_TOPIC" in changed and "MQTT_PAPER_TOPIC" in changed
            assert h.topic == "receiptprinter2/commands"
            assert h.availability_topic == "receiptprinter2/availability"
            assert h.paper_topic == "receiptprinter2/paper"
            assert h.discovery_node() == "receiptprinter2_commands"
        finally:
            monkeypatch.undo()
            importlib.reload(h)


class TestSettingsWatcher:
    """The panel's settings file is applied without restarting the handler."""

    @staticmethod
    def _fingerprint_after_two_reads():
        calls = {"n": 0}

        def fingerprint(path=None):
            calls["n"] += 1
            return ("before",) if calls["n"] <= 2 else ("after",)

        return fingerprint

    def test_change_applies_and_reasserts_the_connection(
            self, monkeypatch, shutdown_state):
        monkeypatch.setattr(settings_store, "fingerprint",
                            self._fingerprint_after_two_reads())
        applied = []
        monkeypatch.setattr(
            h, "apply_runtime_settings",
            lambda env=None, client=None: applied.append(1) or ["MQTT_BROKER"])
        disconnected = []

        class Client:
            def disconnect(self):
                disconnected.append(True)

        reload_event = threading.Event()
        thread = h.start_settings_watcher(Client(), reload_event, interval=0.01)
        deadline = time.time() + 5
        while not disconnected and time.time() < deadline:
            time.sleep(0.01)
        h.SHUTDOWN.set()
        thread.join(2)
        assert applied == [1]
        assert reload_event.is_set()
        assert disconnected == [True]
        assert not thread.is_alive()

    def test_change_that_needs_no_reconnect_does_not_disconnect(
            self, monkeypatch, shutdown_state):
        monkeypatch.setattr(settings_store, "fingerprint",
                            self._fingerprint_after_two_reads())
        applied = []
        monkeypatch.setattr(
            h, "apply_runtime_settings",
            lambda env=None, client=None:
                applied.append(1) or ["PAPER_WIDTH_MM"])
        disconnected = []

        class Client:
            def disconnect(self):
                disconnected.append(True)

        reload_event = threading.Event()
        thread = h.start_settings_watcher(Client(), reload_event, interval=0.01)
        deadline = time.time() + 5
        while not applied and time.time() < deadline:
            time.sleep(0.01)
        h.SHUTDOWN.set()
        thread.join(2)
        assert applied == [1]
        assert not reload_event.is_set()
        assert disconnected == []
        assert not thread.is_alive()


class TestAvailabilityLock:
    def test_settings_swap_waits_for_the_poller_lock(self, monkeypatch):
        # The topic globals are swapped under the poller's lock: a poll in
        # flight must not read a half-swapped set (old availability topic,
        # new paper topic) and publish across the two.
        config = dict(settings_store.DEFAULTS)
        config["MQTT_TOPIC"] = "new/commands"
        monkeypatch.setattr(h.settings_store, "effective",
                            lambda env=None, path=None: config)
        original_topic = h.topic
        monkeypatch.setattr(h, "topic", "old/commands")
        h._AVAIL_LOCK.acquire()
        finished = threading.Event()

        def swap():
            h.apply_runtime_settings(env={})
            finished.set()

        thread = threading.Thread(target=swap)
        thread.start()
        try:
            assert not finished.wait(0.2)
            assert h.topic == "old/commands"
        finally:
            h._AVAIL_LOCK.release()
            monkeypatch.setattr(h, "topic", original_topic)
        thread.join(5)
        assert finished.is_set()
        assert h.topic == "new/commands"


    def test_settings_swap_waits_for_the_poller_lock_before_device_too(
            self, monkeypatch):
        config = dict(settings_store.DEFAULTS)
        config["PRINTER_DEVICE"] = "/dev/new-device"
        monkeypatch.setattr(h.settings_store, "effective",
                            lambda env=None, path=None: config)
        original_device = h.printer_device
        monkeypatch.setattr(h, "printer_device", "/dev/old-device")
        h._AVAIL_LOCK.acquire()
        finished = threading.Event()

        def swap():
            h.apply_runtime_settings(env={})
            finished.set()

        thread = threading.Thread(target=swap)
        thread.start()
        try:
            assert not finished.wait(0.2)
            assert h.printer_device == "/dev/old-device"
        finally:
            h._AVAIL_LOCK.release()
            monkeypatch.setattr(h, "printer_device", original_device)
        thread.join(5)
        assert finished.is_set()
        assert h.printer_device == "/dev/new-device"


class TestMainLoopThreading:
    def test_network_loop_runs_on_its_own_thread(self):
        # Publishing from the worker/poller/panel threads while loop_forever()
        # runs on the main thread is not supported by paho, so the __main__
        # block must drive the network loop with loop_start()/loop_stop().
        tree = ast.parse(inspect.getsource(h))
        main = next(node for node in tree.body
                    if isinstance(node, ast.If)
                    and ast.unparse(node.test) == "__name__ == '__main__'")
        calls = {node.func.attr for node in ast.walk(main)
                 if isinstance(node, ast.Call)
                 and isinstance(node.func, ast.Attribute)}
        assert "loop_start" in calls
        assert "loop_stop" in calls
        assert "loop_forever" not in calls
