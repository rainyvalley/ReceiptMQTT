"""Opt-in TLS / port / web bind settings; defaults keep legacy behaviour."""

import pytest

import printer_mqtt_handler as h


class FakeTlsClient:
    def __init__(self):
        self.calls = []

    def tls_set(self, *a, **k):
        self.calls.append(("tls_set", a, k))

    def tls_insecure_set(self, v):
        self.calls.append(("insecure", v))


def test_tls_off_by_default():
    c = FakeTlsClient()
    assert h.configure_tls(c, {}) is False
    assert c.calls == []


@pytest.mark.parametrize("val", ["", "0", "false", "off", "junk"])
def test_tls_off_values(val):
    c = FakeTlsClient()
    assert h.configure_tls(c, {"MQTT_TLS": val}) is False
    assert c.calls == []


@pytest.mark.parametrize("val", ["1", "true", "YES", "on"])
def test_tls_on_uses_system_cas(val):
    c = FakeTlsClient()
    assert h.configure_tls(c, {"MQTT_TLS": val}) is True
    assert c.calls == [("tls_set", (), {})]


def test_tls_custom_ca_and_insecure():
    c = FakeTlsClient()
    h.configure_tls(c, {"MQTT_TLS": "1", "MQTT_TLS_CA": "/certs/ca.pem",
                        "MQTT_TLS_INSECURE": "1"})
    assert c.calls == [("tls_set", (), {"ca_certs": "/certs/ca.pem"}),
                       ("insecure", True)]


def test_insecure_requires_explicit_opt_in():
    c = FakeTlsClient()
    h.configure_tls(c, {"MQTT_TLS": "1"})
    assert ("insecure", True) not in c.calls


def test_tls_is_configured_once_per_client():
    # paho raises ValueError("SSL/TLS has already been configured.") on a
    # second tls_set(); connect attempts and panel reloads must not repeat it.
    c = FakeTlsClient()
    env = {"MQTT_TLS": "1"}
    assert h.configure_tls(c, env) is True
    assert h.configure_tls(c, env) is True
    assert c.calls == [("tls_set", (), {})]


def test_failed_tls_setup_is_retried():
    # The flag is set only after tls_set() succeeds, so a CA file that is not
    # there yet does not wedge TLS off for the life of the process.
    class FlakyClient(FakeTlsClient):
        def __init__(self):
            super().__init__()
            self.fail = True

        def tls_set(self, *a, **k):
            if self.fail:
                self.fail = False
                raise ValueError("CA file missing")
            super().tls_set(*a, **k)

    c = FlakyClient()
    env = {"MQTT_TLS": "1", "MQTT_TLS_INSECURE": "1"}
    with pytest.raises(ValueError):
        h.configure_tls(c, env)
    assert h.configure_tls(c, env) is True
    assert c.calls == [("tls_set", (), {}), ("insecure", True)]


def test_reapplying_connection_settings_twice_is_safe(monkeypatch):
    # apply_connection_settings() runs before every connect attempt and again
    # on a panel reload; the second TLS setup used to raise and exit() the
    # handler.
    class FakeClient(FakeTlsClient):
        def __init__(self):
            super().__init__()
            self.logins = []
            self.wills = []

        def username_pw_set(self, user, password=None):
            self.logins.append(user)

        def will_set(self, topic, payload, qos=0, retain=False):
            self.wills.append(topic)

    monkeypatch.setenv("MQTT_TLS", "1")
    monkeypatch.delenv("MQTT_TLS_INSECURE", raising=False)
    c = FakeClient()
    h.apply_connection_settings(c)
    h.apply_connection_settings(c)
    assert c.calls == [("tls_set", (), {})]
    assert len(c.wills) == 2


def test_port_default_and_override(monkeypatch):
    monkeypatch.delenv("MQTT_PORT", raising=False)
    assert h._broker_port() == 1883
    for val, want in [("8883", 8883), ("junk", 1883), ("70000", 1883),
                      ("", 1883), ("0", 1883)]:
        monkeypatch.setenv("MQTT_PORT", val)
        assert h._broker_port() == want


def test_web_bind_default_and_override():
    import web_control_panel as w
    assert w.web_bind({}) == "0.0.0.0"
    assert w.web_bind({"WEB_BIND": " "}) == "0.0.0.0"
    assert w.web_bind({"WEB_BIND": "127.0.0.1"}) == "127.0.0.1"
