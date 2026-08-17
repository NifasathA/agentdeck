"""End-to-end through the HTTP layer, with a recording link in place of a device."""

import pytest
from fastapi.testclient import TestClient

from agentdeckd.app import Deck, create_app
from agentdeckd.sessions import SessionTable


class RecordingLink:
    connected = True

    def __init__(self):
        self.sent = []

    def send(self, message):
        self.sent.append(message)
        return True

    def start(self):
        pass

    def stop(self):
        pass


@pytest.fixture
def deck():
    return Deck(link=RecordingLink(), table=SessionTable(capacity=1))


@pytest.fixture
def client(deck):
    with TestClient(create_app(deck, start_link=False)) as c:
        yield c


def post(client, **payload):
    return client.post("/claude", json=payload)


def test_session_lifecycle_drives_the_slot(client, deck):
    post(client, session_id="s1", hook_event_name="SessionStart", cwd="/x/api")
    post(client, session_id="s1", hook_event_name="Notification", source="permission_prompt")
    post(client, session_id="s1", hook_event_name="Stop")
    assert [(m["state"], m["reason"]) for m in deck.link.sent] == [
        ("working", None),
        ("waiting", "permission_prompt"),
        ("done", None),
    ]
    assert all(m["t"] == "slot" and m["i"] == 0 for m in deck.link.sent)


def test_hook_endpoint_returns_204(client):
    assert post(client, session_id="s1", hook_event_name="Stop").status_code == 204


def test_junk_payloads_never_error(client, deck):
    assert client.post("/claude", content=b"not json").status_code == 204
    assert client.post("/claude", json=["a"]).status_code == 204
    assert post(client, hook_event_name="Stop").status_code == 204  # no session_id
    assert post(client, session_id="s1").status_code == 204  # no event name
    assert deck.link.sent == []


def test_resync_pushes_config_then_every_slot(client, deck):
    # The daemon must not depend on the device announcing itself: on the S3's
    # USB-Serial/JTAG peripheral, `hello` only ever arrives at boot, so a daemon
    # started second would otherwise show a stale LED forever.
    post(client, session_id="s1", hook_event_name="PreToolUse", cwd="/x/api")
    deck.link.sent.clear()
    deck.resync()
    assert deck.link.sent == [
        {"t": "cfg", "brightness": 30},
        {"t": "slot", "i": 0, "agent": "claude", "state": "working", "reason": None, "label": "api"},
    ]


def test_resync_is_repeatable(deck):
    deck.resync()
    first = list(deck.link.sent)
    deck.link.sent.clear()
    deck.resync()
    assert deck.link.sent == first


def test_hello_resyncs_config_and_every_slot(client, deck):
    post(client, session_id="s1", hook_event_name="PreToolUse", cwd="/x/api")
    deck.link.sent.clear()
    deck.handle_device_message({"t": "hello", "fw": "0.1.0"})
    assert deck.link.sent == [
        {"t": "cfg", "brightness": 30},
        {"t": "slot", "i": 0, "agent": "claude", "state": "working", "reason": None, "label": "api"},
    ]


def test_key_press_is_logged_not_crashed(deck, caplog):
    with caplog.at_level("INFO"):
        deck.handle_device_message({"t": "key", "i": 0, "press": "short"})
    assert "key 0 short" in caplog.text


def test_unknown_device_message_is_ignored(deck):
    deck.handle_device_message({"t": "wat"})
    assert deck.link.sent == []


def test_brightness_is_capped(deck):
    assert Deck(link=RecordingLink(), table=SessionTable(), brightness=100).brightness == 30


def test_healthz(client):
    assert client.get("/healthz").json() == {"ok": True, "device": True}
