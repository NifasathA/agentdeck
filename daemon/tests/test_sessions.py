import pytest

from agentdeckd.sessions import SessionTable, SlotUpdate
from agentdeckd.state import DONE, IDLE, WAITING, WORKING, HookEvent


def ev(sid, event, source=None, cwd=None, agent="claude"):
    return HookEvent(agent=agent, session_id=sid, event=event, source=source, cwd=cwd)


def test_first_session_takes_slot_zero():
    t = SessionTable(capacity=1)
    up = t.apply(ev("a", "SessionStart"))
    assert up == SlotUpdate(i=0, agent="claude", state=WORKING, reason=None, label=None)


def test_label_comes_from_cwd_basename():
    t = SessionTable(capacity=1)
    up = t.apply(ev("a", "SessionStart", cwd="/Users/x/code/api-refactor/"))
    assert up.label == "api-refactor"


def test_label_sticks_across_later_events():
    t = SessionTable(capacity=1)
    t.apply(ev("a", "SessionStart", cwd="/Users/x/code/api-refactor"))
    up = t.apply(ev("a", "Stop"))
    assert up.state == DONE
    assert up.label == "api-refactor"


def test_repeated_event_emits_nothing():
    t = SessionTable(capacity=1)
    t.apply(ev("a", "PreToolUse"))
    assert t.apply(ev("a", "PreToolUse")) is None


def test_reason_travels_with_waiting_and_clears_after():
    t = SessionTable(capacity=1)
    t.apply(ev("a", "SessionStart"))
    up = t.apply(ev("a", "Notification", "permission_prompt"))
    assert (up.state, up.reason) == (WAITING, "permission_prompt")
    up = t.apply(ev("a", "PreToolUse"))
    assert (up.state, up.reason) == (WORKING, None)


def test_overflow_session_is_tracked_but_emits_nothing():
    t = SessionTable(capacity=1)
    t.apply(ev("a", "SessionStart"))
    assert t.apply(ev("b", "SessionStart")) is None
    assert t.slot_of("b") is None
    assert t.get("b").state == WORKING


def test_release_promotes_the_oldest_waiting_session_with_its_state():
    t = SessionTable(capacity=1)
    t.apply(ev("a", "SessionStart"))
    t.apply(ev("b", "SessionStart"))
    t.apply(ev("b", "Notification", "idle_prompt"))
    up = t.release("a")
    assert up == SlotUpdate(i=0, agent="claude", state=WAITING, reason="idle_prompt", label=None)
    assert t.slot_of("b") == 0


def test_release_with_no_successor_blanks_the_slot():
    t = SessionTable(capacity=1)
    t.apply(ev("a", "SessionStart"))
    assert t.release("a") == SlotUpdate(i=0, agent="claude", state=IDLE)
    assert t.get("a") is None


def test_release_of_unknown_session_is_a_no_op():
    assert SessionTable().release("nope") is None


def test_multi_slot_assignment_fills_lowest_free_index():
    t = SessionTable(capacity=3)
    for sid in ("a", "b", "c"):
        t.apply(ev(sid, "SessionStart"))
    assert [t.slot_of(s) for s in ("a", "b", "c")] == [0, 1, 2]
    t.release("b")
    t.apply(ev("d", "SessionStart"))
    assert t.slot_of("d") == 1


def test_snapshot_covers_every_slot_including_empty_ones():
    t = SessionTable(capacity=3)
    t.apply(ev("a", "SessionStart", cwd="/tmp/proj"))
    snap = t.snapshot()
    assert len(snap) == 3
    assert snap[0] == SlotUpdate(i=0, agent="claude", state=WORKING, reason=None, label="proj")
    assert snap[1] == SlotUpdate(i=1, agent="generic", state=IDLE)


def test_wire_shape_matches_protocol():
    assert SlotUpdate(i=0, agent="claude", state=WORKING, label="x").to_wire() == {
        "t": "slot",
        "i": 0,
        "agent": "claude",
        "state": "working",
        "reason": None,
        "label": "x",
    }


def test_capacity_must_be_positive():
    with pytest.raises(ValueError):
        SessionTable(capacity=0)
