import pytest

from agentdeckd.state import (
    DONE,
    ERROR,
    IDLE,
    STATES,
    WAITING,
    WORKING,
    HookEvent,
    next_state,
    reason_for,
)


def ev(event, source=None):
    return HookEvent(agent="claude", session_id="s1", event=event, source=source)


@pytest.mark.parametrize("name", ["SessionStart", "UserPromptSubmit", "PreToolUse"])
def test_activity_events_go_working(name):
    assert next_state(IDLE, ev(name)) == WORKING


@pytest.mark.parametrize("source", ["permission_prompt", "idle_prompt"])
def test_notification_blocks_on_human(source):
    assert next_state(WORKING, ev("Notification", source)) == WAITING


def test_notification_with_other_source_is_inert():
    assert next_state(WORKING, ev("Notification", "auth_success")) == WORKING
    assert next_state(WAITING, ev("Notification", None)) == WAITING


def test_stop_goes_done():
    assert next_state(WORKING, ev("Stop")) == DONE


def test_unknown_event_never_changes_state():
    for start in STATES:
        assert next_state(start, ev("PostCompact")) == start
        assert next_state(start, ev("")) == start


def test_working_wins_from_any_prior_state():
    for start in STATES:
        assert next_state(start, ev("PreToolUse")) == WORKING


def test_done_then_new_turn_returns_to_working():
    s = next_state(WORKING, ev("Stop"))
    assert s == DONE
    assert next_state(s, ev("UserPromptSubmit")) == WORKING


def test_error_state_is_not_produced_by_hooks():
    # ERROR is set by the daemon (serial/transport failures), never by a hook.
    for name in ["SessionStart", "PreToolUse", "Stop", "Notification"]:
        assert next_state(IDLE, ev(name)) != ERROR


def test_reason_only_set_for_notifications():
    assert reason_for(ev("Notification", "permission_prompt")) == "permission_prompt"
    assert reason_for(ev("Stop")) is None
    assert reason_for(ev("PreToolUse")) is None
