"""Dropped/failed job reporting to MQTT, using a fake client."""

import json
import threading
import time
import types

import pytest

import printer_mqtt_handler as h


class FakeClient:
    def __init__(self, fail=False):
        self.published = []
        self.fail = fail

    def publish(self, topic, payload, qos=0, retain=False):
        if self.fail:
            raise RuntimeError("broker gone")
        self.published.append((topic, payload, qos, retain))


@pytest.fixture(autouse=True)
def fake_client(monkeypatch):
    h.shutdown_worker()
    h._COUNTER_STATE.update(client=None, published_at=0.0, dropped=0,
                            failed=0, dirty=False)
    h._LAST_ERROR_STATE.update(client=None, published_at=0.0, pending=None)
    c = FakeClient()
    monkeypatch.setattr(h, "_CLIENT", c)
    yield c
    h.shutdown_worker()


def last_error(client):
    msgs = [p for p in client.published if p[0] == h.last_error_topic]
    return json.loads(msgs[-1][1])


def test_queue_full_drop_is_published(fake_client):
    gate = threading.Event()
    w = h.PrintWorker(maxsize=1, reporter=h.report_event)
    try:
        w.submit(gate.wait, label="busy")
        while w._queue.qsize():   # worker has picked up the first job
            pass
        w.submit(lambda: None, label="queued")
        assert w.submit(lambda: None, label="x" * 500) is False
    finally:
        gate.set()
        w.stop(timeout=5)
    body = last_error(fake_client)
    assert body["kind"] == "dropped"
    assert body["dropped_total"] == 1 and body["failed_total"] == 0
    assert "timestamp" in body
    assert len(body["message"]) < 100          # title is capped
    topics = {p[0]: p for p in fake_client.published}
    assert topics[h.dropped_total_topic][1] == "1"
    assert topics[h.dropped_total_topic][3] is True   # retained


def test_failed_job_is_published_without_payload_body(fake_client):
    def boom():
        raise OSError("device exploded")
    boom.label = "Receipt"
    w = h.PrintWorker(maxsize=2, reporter=h.report_event)
    try:
        w.submit(boom, label="Receipt")
        w.flush()
    finally:
        w.stop(timeout=5)
    body = last_error(fake_client)
    assert body["kind"] == "failed" and body["failed_total"] == 1
    assert "device exploded" in body["message"]
    assert {p[0]: p for p in fake_client.published}[h.failed_total_topic][1] == "1"


def test_on_message_failure_reports_title_only(fake_client, monkeypatch):
    def bad_print(title, message):
        raise RuntimeError("gs failed")
    monkeypatch.setattr(h, "print_job", bad_print)

    class Msg:
        topic = "printer/commands"
        payload = json.dumps({"printer_name": "P", "title": "T" * 100,
                              "message": "SECRET-BODY"}).encode()
    h.on_message(None, None, Msg())
    h.flush_jobs()
    raw = fake_client.published[0][1]
    assert "SECRET-BODY" not in raw
    assert "T" * (h.ERROR_TITLE_CAP + 1) not in raw
    assert "gs failed" in json.loads(raw)["message"]


def test_publish_errors_are_swallowed(monkeypatch, capsys):
    monkeypatch.setattr(h, "_CLIENT", FakeClient(fail=True))
    h.report_event("failed", "t", "boom", 0, 1)    # must not raise
    assert "Could not publish" in capsys.readouterr().out


def test_no_client_is_a_noop(monkeypatch):
    monkeypatch.setattr(h, "_CLIENT", None)
    h.report_event("dropped", "t", "", 1, 0)


def test_reporter_failure_does_not_break_worker():
    def bad_reporter(*a):
        raise RuntimeError("nope")
    ran = []
    w = h.PrintWorker(maxsize=2, reporter=bad_reporter)
    try:
        w.submit(lambda: 1 / 0)
        w.submit(lambda: ran.append(1))
        w.flush()
    finally:
        w.stop(timeout=5)
    assert ran == [1]


def test_on_connect_publishes_initial_counters(fake_client, monkeypatch):
    monkeypatch.setattr(h, "ANNOUNCED", True)   # no boot receipt in this test

    class C(FakeClient):
        def subscribe(self, *a, **k):
            return 0, 9
    c = C()
    h._CLIENT = c
    old = h.AVAILABILITY_THREAD
    h.AVAILABILITY_THREAD = threading.Thread(target=lambda: None)
    h.AVAILABILITY_THREAD.start()
    try:
        h.AVAILABILITY_THREAD = type("T", (), {"is_alive": lambda s: True})()
        h.on_connect(c, None, None, 0)
        # Counters are published once the broker grants the subscription.
        h.on_subscribe(c, None, 9, (1,))
    finally:
        h.AVAILABILITY_THREAD = old
    sent = {p[0]: p[1] for p in c.published}
    assert sent[h.dropped_total_topic] == "0"
    assert sent[h.failed_total_topic] == "0"


def test_counter_updates_are_coalesced(fake_client, monkeypatch):
    # A flood of drops must not mean two retained publishes per drop: one
    # update per second goes out, the rest are held and flushed by the poller.
    now = [1000.0]
    monkeypatch.setattr(h.time, "monotonic", lambda: now[0])
    h._COUNTER_STATE.update(client=None, published_at=0.0, dropped=0,
                            failed=0, dirty=False)
    h.publish_counters(1, 0)
    assert {p[0] for p in fake_client.published} >= {
        h.dropped_total_topic, h.failed_total_topic}
    fake_client.published.clear()

    now[0] += 0.2
    h.publish_counters(2, 0)
    assert fake_client.published == []

    now[0] += 0.2
    h.publish_counters(3, 1)          # latest values are remembered
    assert fake_client.published == []

    h.flush_counters()
    sent = {p[0]: p[1] for p in fake_client.published}
    assert sent[h.dropped_total_topic] == "3"
    assert sent[h.failed_total_topic] == "1"
    assert fake_client.published[-1][3] is True          # retained

    # nothing is dirty any more, so a second flush publishes nothing
    fake_client.published.clear()
    h.flush_counters()
    assert fake_client.published == []


def test_queue_full_publish_is_logged_not_raised(monkeypatch, capsys):
    class Info:
        rc = 15

    class Full:
        def publish(self, *a, **k):
            return Info()

    monkeypatch.setattr(h, "_CLIENT", Full())
    monkeypatch.setattr(h, "mqtt",
                        types.SimpleNamespace(MQTT_ERR_QUEUE_SIZE=15))
    assert h._safe_publish("some/topic", "payload") is False   # not queued
    out = capsys.readouterr().out
    assert "outbound queue full" in out
    assert str(h.MAX_QUEUED_MESSAGES) in out


def test_failed_last_error_publish_stays_pending_and_flush_retries(
        monkeypatch):
    monkeypatch.setattr(h, "_CLIENT", FakeClient(fail=True))
    h._LAST_ERROR_STATE.update(client=None, published_at=0.0, pending=None)
    h.report_event("failed", "t", "boom", 0, 1)
    assert h._LAST_ERROR_STATE["pending"] is not None

    good = FakeClient()
    monkeypatch.setattr(h, "_CLIENT", good)
    h.flush_last_error()
    assert last_error(good)["kind"] == "failed"
    assert h._LAST_ERROR_STATE["pending"] is None


def test_first_last_error_publish_failure_is_retried_on_next_event(
        monkeypatch):
    bad = FakeClient(fail=True)
    monkeypatch.setattr(h, "_CLIENT", bad)
    h._LAST_ERROR_STATE.update(client=None, published_at=0.0, pending=None)
    h.report_event("dropped", "first", "", 1, 0)
    assert h._LAST_ERROR_STATE["pending"] is not None

    good = FakeClient()
    monkeypatch.setattr(h, "_CLIENT", good)
    h.report_event("failed", "second", "boom", 1, 1)
    body = last_error(good)
    assert body["kind"] == "failed" and "second" in body["message"]
    assert h._LAST_ERROR_STATE["pending"] is None


def test_stale_counter_snapshot_does_not_rewind_totals(fake_client, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(h.time, "monotonic", lambda: now[0])
    h.publish_counters(6, 2, force=True)
    h.publish_counters(5, 1, force=True)
    assert h._COUNTER_STATE["dropped"] == 6
    assert h._COUNTER_STATE["failed"] == 2
    sent = {p[0]: p[1] for p in fake_client.published}
    assert sent[h.dropped_total_topic] == "6"
    assert sent[h.failed_total_topic] == "2"


def test_held_back_counter_is_flushed_without_waiting_for_poll_interval(
        fake_client, settings_file, monkeypatch):
    monkeypatch.setattr(h, "printer_device_status",
                        lambda path=None: (True, "probe"))
    monkeypatch.setattr(h, "query_paper", lambda: None)
    h.SHUTDOWN.clear()
    t = h.publish_availability(fake_client, interval=60)
    try:
        deadline = time.time() + 3
        while not fake_client.published and time.time() < deadline:
            time.sleep(0.01)
        h.publish_counters(1, 0)          # first update goes out at once
        fake_client.published.clear()
        h.publish_counters(2, 1)          # held by the 1 s coalescing window
        assert fake_client.published == []
        start = time.time()
        deadline = start + 4
        sent = {}
        while time.time() < deadline:
            sent = {p[0]: p[1] for p in fake_client.published}
            if sent.get(h.dropped_total_topic) == "2":
                break
            time.sleep(0.02)
        assert sent.get(h.dropped_total_topic) == "2"
        assert sent.get(h.failed_total_topic) == "1"
        assert time.time() - start < 4
    finally:
        h.SHUTDOWN.set()
        t.join(3)
        h.SHUTDOWN.clear()


def test_failed_counter_publish_stays_dirty_and_flush_retries(monkeypatch):
    # A queue-full / broker-gone publish used to clear "dirty" before trying,
    # so flush_counters never retried and the retained totals stayed stale.
    monkeypatch.setattr(h, "_CLIENT", FakeClient(fail=True))
    h._COUNTER_STATE.update(client=None, published_at=0.0, dropped=0,
                            failed=0, dirty=False)
    h.publish_counters(4, 2, force=True)
    assert h._COUNTER_STATE["dirty"] is True

    good = FakeClient()
    monkeypatch.setattr(h, "_CLIENT", good)
    h.flush_counters()
    sent = {p[0]: p[1] for p in good.published}
    assert sent[h.dropped_total_topic] == "4"
    assert sent[h.failed_total_topic] == "2"
    assert h._COUNTER_STATE["dirty"] is False


def test_counter_publish_cannot_overtake_a_newer_snapshot(monkeypatch):
    # Two threads publishing concurrently must not let the older snapshot go
    # out after the newer one, which would make the retained totals regress.
    recorded = []
    started = threading.Event()
    finished = threading.Event()
    racer_thread = []

    def fake_publish(topic, payload, retain=True, qos=1):
        recorded.append((topic, payload))
        if not started.is_set():
            started.set()

            def racer():
                h.publish_counters(2, 0, force=True)
                finished.set()

            thread = threading.Thread(target=racer)
            racer_thread.append(thread)
            thread.start()
            finished.wait(0.5)      # proceeds only if the racer is not serialized
        return True

    monkeypatch.setattr(h, "_safe_publish", fake_publish)
    h._COUNTER_STATE.update(client=None, published_at=0.0, dropped=0,
                            failed=0, dirty=False)
    h.publish_counters(1, 0, force=True)
    racer_thread[0].join(5)
    dropped_payloads = [payload for topic, payload in recorded
                        if topic == h.dropped_total_topic]
    assert dropped_payloads == ["1", "2"]


def test_last_error_updates_are_coalesced(fake_client, monkeypatch):
    # One retained publish per event would let a flood fill the outbound
    # queue with last_error messages; the first goes out, the newest of the
    # rest waits for the availability poll's flush.
    now = [1000.0]
    monkeypatch.setattr(h.time, "monotonic", lambda: now[0])
    h._LAST_ERROR_STATE.update(client=None, published_at=0.0, pending=None)
    for i in range(5):
        h.report_event("failed", f"t{i}", "boom", 0, i + 1)
    errors = [p for p in fake_client.published if p[0] == h.last_error_topic]
    assert len(errors) == 1

    h.flush_last_error()
    errors = [p for p in fake_client.published if p[0] == h.last_error_topic]
    assert len(errors) == 2
    assert json.loads(errors[-1][1])["failed_total"] == 5

    fake_client.published.clear()
    h.flush_last_error()                      # nothing is pending any more
    assert fake_client.published == []
