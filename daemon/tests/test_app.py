"""End-to-end through the HTTP layer, with a recording link in place of a device."""

import pytest
from fastapi.testclient import TestClient

from agentdeckd.app import Deck, create_app
from agentdeckd.sessions import SessionTable
from agentdeckd.state import HookEvent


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
def deck4():
    return Deck(link=RecordingLink(), table=SessionTable(capacity=4))


@pytest.fixture
def client4(deck4):
    with TestClient(create_app(deck4, start_link=False)) as c:
        yield c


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


def test_overflow_session_is_logged_loudly(client, deck, caplog):
    # A session that never reaches the deck must not be silent -- otherwise it
    # is indistinguishable from a hook that never fired.
    post(client, session_id="first", hook_event_name="SessionStart")
    with caplog.at_level("INFO"):
        post(client, session_id="second-session-id", hook_event_name="SessionStart")
    assert "NO SLOT" in caplog.text
    assert "second-s" in caplog.text


def test_handled_hook_is_logged_with_slot(client, deck, caplog):
    with caplog.at_level("INFO"):
        post(client, session_id="abc12345", hook_event_name="SessionStart")
    assert "SessionStart -> working [slot 0]" in caplog.text


def test_concurrent_sessions_get_their_own_tiles(client4, deck4):
    post(client4, session_id="s1", hook_event_name="SessionStart", cwd="/x/one")
    post(client4, session_id="s2", hook_event_name="SessionStart", cwd="/x/two")
    post(client4, session_id="s3", hook_event_name="Notification", source="permission_prompt")
    assert [(m["i"], m["state"]) for m in deck4.link.sent] == [
        (0, "working"),
        (1, "working"),
        (2, "waiting"),
    ]


def test_session_end_frees_the_tile(client4, deck4):
    post(client4, session_id="s1", hook_event_name="SessionStart")
    deck4.link.sent.clear()
    post(client4, session_id="s1", hook_event_name="SessionEnd")
    assert deck4.link.sent == [
        {"t": "slot", "i": 0, "agent": "claude", "state": "idle", "reason": None, "label": None}
    ]
    assert deck4.table.get("s1") is None


def test_freed_tile_goes_to_a_waiting_session_with_its_state(client, deck):
    # capacity 1: s2 is invisible until s1 exits, then inherits the tile.
    post(client, session_id="s1", hook_event_name="SessionStart")
    post(client, session_id="s2", hook_event_name="Notification", source="permission_prompt")
    deck.link.sent.clear()
    post(client, session_id="s1", hook_event_name="SessionEnd")
    assert deck.link.sent == [
        {"t": "slot", "i": 0, "agent": "claude", "state": "waiting",
         "reason": "permission_prompt", "label": None}
    ]
    assert deck.table.slot_of("s2") == 0


def test_session_end_for_unknown_session_is_harmless(client4, deck4):
    post(client4, session_id="ghost", hook_event_name="SessionEnd")
    assert deck4.link.sent == []


def test_hello_resizes_the_table_to_the_devices_slot_count(client, deck, caplog):
    # Configured for 1, device reports 4. The device wins -- otherwise tiles
    # past the configured end sit dark with no symptom to notice.
    post(client, session_id="s1", hook_event_name="SessionStart")
    post(client, session_id="s2", hook_event_name="SessionStart")
    assert deck.table.slot_of("s2") is None
    with caplog.at_level("INFO"):
        deck.handle_device_message({"t": "hello", "fw": "0.1.0", "slots": 4})
    assert deck.table.capacity == 4
    assert deck.table.slot_of("s2") == 1
    assert "capacity now 4" in caplog.text


def test_shrinking_capacity_evicts_the_newest_sessions(deck4):
    for sid in ("a", "b", "c", "d"):
        deck4.handle_hook(HookEvent(agent="claude", session_id=sid, event="SessionStart"))
    deck4.handle_device_message({"t": "hello", "slots": 2})
    assert [deck4.table.slot_of(s) for s in ("a", "b", "c", "d")] == [0, 1, None, None]


def test_hello_without_slots_leaves_capacity_alone(deck4):
    deck4.handle_device_message({"t": "hello", "fw": "0.1.0"})
    assert deck4.table.capacity == 4


def test_hello_with_nonsense_slots_is_ignored(deck4):
    for bad in (0, -1, "four", None, 2.5):
        deck4.handle_device_message({"t": "hello", "slots": bad})
        assert deck4.table.capacity == 4


def test_hello_does_not_ask_whoami_again(client, deck):
    # whoami is answered with hello, and hello resyncs. If resync asked whoami
    # the two would ping-pong forever -- which they did, at ~300 messages/sec.
    deck.handle_device_message({"t": "hello", "fw": "0.1.0", "slots": 4})
    assert {"t": "whoami"} not in deck.link.sent


def test_on_connect_asks_whoami_exactly_once(deck):
    deck.on_connect()
    assert deck.link.sent.count({"t": "whoami"}) == 1
    assert deck.link.sent[0] == {"t": "whoami"}


def test_unknown_device_message_is_ignored(deck):
    deck.handle_device_message({"t": "wat"})
    assert deck.link.sent == []


def test_brightness_is_capped(deck):
    assert Deck(link=RecordingLink(), table=SessionTable(), brightness=100).brightness == 30


def test_healthz(client):
    assert client.get("/healthz").json() == {"ok": True, "device": True}
