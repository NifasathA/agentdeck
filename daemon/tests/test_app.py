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

    # -- helpers -------------------------------------------------------
    def views(self):
        return [m for m in self.sent if m.get("t") == "view"]

    def slots(self):
        return [m for m in self.sent if m.get("t") == "slot"]

    def last_view(self):
        return self.views()[-1]

    def last_screen(self):
        """Tiles from the most recent view push, as (i, state, label)."""
        out = []
        for m in reversed(self.sent):
            if m.get("t") == "view":
                break
            if m.get("t") == "slot":
                out.append((m["i"], m["state"], m["label"]))
        return list(reversed(out))


@pytest.fixture
def deck():
    return Deck(link=RecordingLink(), table=SessionTable(page_size=4))


@pytest.fixture
def client(deck):
    with TestClient(create_app(deck, start_link=False)) as c:
        yield c


def post(client, **payload):
    return client.post("/claude", json=payload)


def start(client, *sids):
    for sid in sids:
        post(client, session_id=sid, hook_event_name="SessionStart", cwd=f"/x/{sid}")


# -- hook plumbing -------------------------------------------------------


def test_session_lifecycle_drives_its_tile(client, deck):
    post(client, session_id="s1", hook_event_name="SessionStart", cwd="/x/api")
    post(client, session_id="s1", hook_event_name="Notification", source="permission_prompt")
    post(client, session_id="s1", hook_event_name="Stop")
    states = [(m["state"], m["reason"]) for m in deck.link.slots()]
    assert states == [("working", None), ("waiting", "permission_prompt"), ("done", None)]


def test_hook_endpoint_returns_204(client):
    assert post(client, session_id="s1", hook_event_name="Stop").status_code == 204


def test_junk_payloads_never_error(client, deck):
    assert client.post("/claude", content=b"not json").status_code == 204
    assert client.post("/claude", json=["a"]).status_code == 204
    assert post(client, hook_event_name="Stop").status_code == 204  # no session_id
    assert post(client, session_id="s1").status_code == 204  # no event name
    assert deck.link.sent == []


# -- layout --------------------------------------------------------------


def test_tile_count_follows_the_session_count(client, deck):
    for n, sid in enumerate(("a", "b", "c", "d"), start=1):
        start(client, sid)
        assert deck.link.last_view()["tiles"] == n


def test_fifth_session_opens_a_second_page(client, deck):
    start(client, *"abcde")
    view = deck.link.last_view()
    assert (view["tiles"], view["page"], view["pages"]) == (4, 0, 2)
    assert [label for _, _, label in deck.link.last_screen()] == ["a", "b", "c", "d"]


def test_session_end_reflows_the_screen(client, deck):
    start(client, *"abcde")
    post(client, session_id="e", hook_event_name="SessionEnd")
    assert deck.link.last_view() == {
        "t": "view", "tiles": 4, "page": 0, "pages": 1, "attn": [0],
    }


# -- swiping -------------------------------------------------------------


def test_swipe_shows_the_next_page(client, deck):
    start(client, *"abcde")
    deck.handle_device_message({"t": "swipe", "d": 1})
    assert deck.link.last_view() == {
        "t": "view", "tiles": 1, "page": 1, "pages": 2, "attn": [0, 0],
    }
    assert [label for _, _, label in deck.link.last_screen()] == ["e"]


def test_swipe_wraps_around(client, deck):
    start(client, *"abcde")
    deck.handle_device_message({"t": "swipe", "d": 1})
    deck.handle_device_message({"t": "swipe", "d": 1})
    assert deck.link.last_view()["page"] == 0


def test_swipe_with_one_page_pushes_nothing(client, deck):
    start(client, "a")
    deck.link.sent.clear()
    deck.handle_device_message({"t": "swipe", "d": 1})
    assert deck.link.sent == []


def test_bad_swipe_is_ignored(client, deck):
    start(client, *"abcde")
    deck.link.sent.clear()
    for bad in (0, 2, "left", None):
        deck.handle_device_message({"t": "swipe", "d": bad})
    assert deck.link.sent == []


def test_offscreen_session_does_not_redraw_the_screen(client, deck):
    start(client, *"abcde")
    deck.link.sent.clear()
    # "e" is on page 2 and this change is not attention-worthy, so nothing on
    # screen -- tiles or dots -- depends on it.
    post(client, session_id="e", hook_event_name="Stop")
    assert deck.link.sent == []


def test_offscreen_session_needing_attention_lights_its_page_dot(client, deck):
    start(client, *"abcde")
    deck.link.sent.clear()
    post(client, session_id="e", hook_event_name="Notification", source="permission_prompt")
    assert deck.link.last_view()["attn"] == [0, 1]


def test_offscreen_session_is_logged_as_offscreen(client, deck, caplog):
    start(client, *"abcde")
    with caplog.at_level("INFO"):
        post(client, session_id="e", hook_event_name="Stop")
    assert "OFFSCREEN" in caplog.text


# -- key presses ---------------------------------------------------------


def test_key_resolves_the_tile_to_a_session(client, deck, caplog):
    start(client, "alpha", "beta")
    with caplog.at_level("INFO"):
        deck.handle_device_message({"t": "key", "i": 1, "press": "short"})
    assert "beta" in caplog.text


def test_key_on_an_empty_tile_is_harmless(client, deck, caplog):
    start(client, "alpha")
    with caplog.at_level("INFO"):
        deck.handle_device_message({"t": "key", "i": 3, "press": "short"})
    assert "empty tile" in caplog.text


def test_the_same_tile_means_a_different_session_after_a_swipe(client, deck):
    start(client, *"abcde")
    assert deck.table.session_at_tile(0).session_id == "a"
    deck.handle_device_message({"t": "swipe", "d": 1})
    assert deck.table.session_at_tile(0).session_id == "e"  # same tile, page 2


# -- device handshake ----------------------------------------------------


def test_resync_pushes_config_then_the_view(client, deck):
    start(client, "a")
    deck.link.sent.clear()
    deck.resync()
    assert deck.link.sent[0] == {"t": "cfg", "brightness": 30}
    assert deck.link.sent[1]["t"] == "view"
    assert deck.link.sent[2]["t"] == "slot"


def test_on_connect_asks_whoami_exactly_once(deck):
    deck.on_connect()
    assert deck.link.sent.count({"t": "whoami"}) == 1
    assert deck.link.sent[0] == {"t": "whoami"}


def test_hello_does_not_ask_whoami_again(deck):
    # whoami is answered with hello, and hello resyncs. If resync asked whoami
    # the two would ping-pong forever -- which they did, at ~300 messages/sec.
    deck.handle_device_message({"t": "hello", "fw": "0.1.0", "slots": 4})
    assert {"t": "whoami"} not in deck.link.sent


def test_hello_adopts_the_devices_tiles_per_page(client, deck, caplog):
    start(client, *"abcde")
    with caplog.at_level("INFO"):
        deck.handle_device_message({"t": "hello", "slots": 2})
    assert deck.table.page_size == 2
    assert deck.link.last_view()["pages"] == 3
    assert "page size now 2" in caplog.text


def test_hello_without_slots_leaves_the_page_size_alone(deck):
    deck.handle_device_message({"t": "hello", "fw": "0.1.0"})
    assert deck.table.page_size == 4


def test_hello_with_nonsense_slots_is_ignored(deck):
    for bad in (0, -1, "four", None, 2.5):
        deck.handle_device_message({"t": "hello", "slots": bad})
        assert deck.table.page_size == 4


def test_unknown_device_message_is_ignored(deck):
    deck.handle_device_message({"t": "wat"})
    assert deck.link.sent == []


def test_brightness_is_capped(deck):
    assert Deck(link=RecordingLink(), table=SessionTable(), brightness=100).brightness == 30


def test_healthz(client):
    assert client.get("/healthz").json() == {"ok": True, "device": True}


# -- focus on press ------------------------------------------------------


def test_terminal_info_is_captured_from_query_params(client, deck):
    client.post(
        "/claude?tty=/dev/ttys004&term=vscode",
        json={"session_id": "s1", "hook_event_name": "SessionStart", "cwd": "/x/proj"},
    )
    s = deck.table.get("s1")
    assert (s.tty, s.term, s.cwd) == ("/dev/ttys004", "vscode", "/x/proj")


def test_terminal_info_survives_a_later_hook_without_it(client, deck):
    client.post(
        "/claude?tty=/dev/ttys004&term=vscode",
        json={"session_id": "s1", "hook_event_name": "SessionStart", "cwd": "/x/proj"},
    )
    post(client, session_id="s1", hook_event_name="Stop")  # no query params
    s = deck.table.get("s1")
    assert (s.tty, s.term) == ("/dev/ttys004", "vscode")


def test_long_pressing_a_tile_focuses_that_session(client, deck, monkeypatch):
    calls = []
    monkeypatch.setattr(
        "agentdeckd.app.actions.focus_async", lambda *a: calls.append(a)
    )
    client.post(
        "/claude?tty=/dev/ttys004&term=vscode",
        json={"session_id": "s1", "hook_event_name": "SessionStart", "cwd": "/x/proj"},
    )
    deck.handle_device_message({"t": "key", "i": 0, "press": "long"})
    assert calls == [("vscode", "/dev/ttys004", "/x/proj")]


def test_short_pressing_a_tile_opens_the_detail_screen(client, deck):
    start(client, "alpha")
    deck.link.sent.clear()
    deck.handle_device_message({"t": "key", "i": 0, "press": "short"})
    detail = deck.link.sent[-1]
    assert detail["t"] == "detail"
    assert detail["label"] == "alpha"
    assert deck.detail_session == "alpha"


def test_pressing_an_empty_tile_focuses_nothing(client, deck, monkeypatch):
    calls = []
    monkeypatch.setattr(
        "agentdeckd.app.actions.focus_async", lambda *a: calls.append(a)
    )
    deck.handle_device_message({"t": "key", "i": 2, "press": "long"})
    assert calls == []


# -- detail screen -------------------------------------------------------


def test_detail_shows_the_last_tool_the_session_ran(client, deck):
    client.post("/claude", json={
        "session_id": "s1", "hook_event_name": "PreToolUse", "cwd": "/x/proj",
        "tool_name": "Bash", "tool_input": {"command": "pytest -q"},
    })
    deck.link.sent.clear()
    deck.show_detail("s1")
    detail = deck.link.sent[-1]
    assert detail["tool"] == "Bash"
    assert detail["body"] == "pytest -q"
    assert detail["actions"] == "none"  # nothing is pending, so nothing to approve


def test_detail_for_an_unknown_session_does_nothing(deck):
    assert deck.show_detail("ghost") is False
    assert deck.link.sent == []


def test_grid_updates_do_not_yank_away_the_detail_screen(client, deck):
    start(client, "alpha", "beta")
    deck.handle_device_message({"t": "key", "i": 0, "press": "short"})
    deck.link.sent.clear()
    post(client, session_id="beta", hook_event_name="Stop")  # unrelated session
    assert deck.link.views() == []


def test_back_returns_to_the_grid(client, deck):
    start(client, "alpha")
    deck.handle_device_message({"t": "key", "i": 0, "press": "short"})
    deck.link.sent.clear()
    deck.handle_device_message({"t": "back"})
    assert deck.detail_session is None
    assert deck.link.views() != []


# -- the approval timeout chain enforces itself --------------------------


def approve(client, wait=None, session="s1", command="rm -rf /tmp/x"):
    url = "/decision" + (f"?wait={wait}" if wait else "")
    return client.post(url, json={
        "session_id": session, "hook_event_name": "PermissionRequest",
        "cwd": "/x/proj", "tool_name": "Bash", "tool_input": {"command": command},
    })


def test_daemon_holds_for_less_than_the_caller_will_wait(client, deck):
    # The caller waits 3s, so the daemon must answer inside that, whatever it
    # is configured for -- otherwise the deck offers buttons to nobody.
    deck.broker.wait_s = 600
    import time
    started = time.monotonic()
    r = approve(client, wait=3)
    elapsed = time.monotonic() - started
    assert r.json()["decision"] == "escalate"
    assert elapsed < 3, f"held {elapsed:.1f}s, longer than the caller waits"


def test_a_shorter_configured_wait_still_wins(client, deck):
    deck.broker.wait_s = 0.05
    r = approve(client, wait=600)
    assert r.json()["decision"] == "escalate"


def test_a_bogus_wait_is_ignored(client, deck):
    deck.broker.wait_s = 0.05
    assert approve(client, wait="soon").json()["decision"] == "escalate"


def test_no_deck_means_no_waiting_at_all(client, deck):
    deck.link.connected = False
    try:
        r = approve(client, wait=600)
        assert r.json()["decision"] == "escalate"
        assert "not connected" in r.json()["reason"]
    finally:
        deck.link.connected = True
