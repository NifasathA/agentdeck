import pytest

from agentdeckd.sessions import SessionTable, SlotUpdate
from agentdeckd.state import DONE, IDLE, WAITING, WORKING, HookEvent


def ev(sid, event, source=None, cwd=None, agent="claude"):
    return HookEvent(agent=agent, session_id=sid, event=event, source=source, cwd=cwd)


def start(table, *sids):
    for sid in sids:
        table.apply(ev(sid, "SessionStart", cwd=f"/x/{sid}"))


# -- single page ---------------------------------------------------------


def test_one_session_fills_one_tile():
    t = SessionTable()
    assert t.apply(ev("a", "SessionStart", cwd="/x/api-refactor")) is True
    v = t.view()
    assert (v.tiles, v.page, v.pages) == (1, 0, 1)
    assert v.slots == [SlotUpdate(i=0, agent="claude", state=WORKING, label="api-refactor")]


def test_empty_table_still_shows_one_idle_tile():
    v = SessionTable().view()
    assert (v.tiles, v.pages) == (1, 1)
    assert v.slots == [SlotUpdate(i=0, agent="generic", state=IDLE)]


def test_tiles_grow_with_the_session_count():
    t = SessionTable()
    for n, sid in enumerate(("a", "b", "c", "d"), start=1):
        t.apply(ev(sid, "SessionStart"))
        assert t.view().tiles == n


def test_label_comes_from_cwd_and_sticks():
    t = SessionTable()
    t.apply(ev("a", "SessionStart", cwd="/Users/x/code/api-refactor/"))
    t.apply(ev("a", "Stop"))
    assert t.view().slots[0].label == "api-refactor"
    assert t.view().slots[0].state == DONE


def test_reason_travels_with_waiting_then_clears():
    t = SessionTable()
    start(t, "a")
    t.apply(ev("a", "Notification", "permission_prompt"))
    assert t.view().slots[0].reason == "permission_prompt"
    t.apply(ev("a", "PreToolUse"))
    assert t.view().slots[0].reason is None


def test_repeated_event_needs_no_redraw():
    t = SessionTable()
    start(t, "a")  # SessionStart already put it in `working`
    assert t.apply(ev("a", "PreToolUse")) is False  # still working, nothing to draw
    assert t.apply(ev("a", "Stop")) is True         # working -> done
    assert t.apply(ev("a", "Stop")) is False        # already done


# -- paging --------------------------------------------------------------


def test_five_sessions_make_two_pages():
    t = SessionTable(page_size=4)
    start(t, "a", "b", "c", "d", "e")
    assert t.pages == 2
    v = t.view()
    assert (v.tiles, v.page) == (4, 0)
    assert [s.label for s in v.slots] == ["a", "b", "c", "d"]


def test_second_page_holds_the_remainder():
    t = SessionTable(page_size=4)
    start(t, "a", "b", "c", "d", "e")
    t.turn_page(1)
    v = t.view()
    assert (v.tiles, v.page, v.pages) == (1, 1, 2)
    assert [s.label for s in v.slots] == ["e"]


def test_swipe_wraps_both_ways():
    t = SessionTable(page_size=4)
    start(t, *"abcde")
    assert t.turn_page(1) is True and t.page == 1
    assert t.turn_page(1) is True and t.page == 0   # wrapped forward
    assert t.turn_page(-1) is True and t.page == 1  # wrapped backward


def test_swipe_is_a_no_op_with_a_single_page():
    t = SessionTable()
    start(t, "a", "b")
    assert t.turn_page(1) is False
    assert t.page == 0


def test_set_page_clamps_instead_of_raising():
    t = SessionTable(page_size=4)
    start(t, *"abcde")
    t.set_page(99)
    assert t.page == 1
    t.set_page(-5)
    assert t.page == 0


def test_page_count_grows_and_shrinks_with_sessions():
    t = SessionTable(page_size=4)
    start(t, *"abcd")
    assert t.pages == 1
    start(t, "e")
    assert t.pages == 2
    t.release("e")
    assert t.pages == 1


def test_releasing_the_last_session_on_a_page_pulls_you_back():
    t = SessionTable(page_size=4)
    start(t, *"abcde")
    t.turn_page(1)
    assert t.page == 1
    t.release("e")  # that page no longer exists
    assert t.page == 0
    assert t.view().tiles == 4


def test_offscreen_state_change_needs_no_redraw():
    # Off-screen and not attention-worthy: nothing on screen depends on it.
    t = SessionTable(page_size=4)
    start(t, *"abcde")  # "e" is on page 2, we are on page 1
    assert t.apply(ev("e", "Stop")) is False


def test_visible_state_change_needs_a_redraw():
    t = SessionTable(page_size=4)
    start(t, *"abcde")
    assert t.apply(ev("a", "Notification", "permission_prompt")) is True


def test_a_new_session_always_redraws_even_if_offscreen():
    # It changes the page count, so the dots must be redrawn.
    t = SessionTable(page_size=4)
    start(t, *"abcd")
    assert t.apply(ev("e", "SessionStart")) is True


def test_release_of_unknown_session_is_a_no_op():
    assert SessionTable().release("nope") is False


def test_session_at_tile_maps_screen_position_to_session():
    t = SessionTable(page_size=4)
    start(t, *"abcde")
    assert t.session_at_tile(0).session_id == "a"
    assert t.session_at_tile(3).session_id == "d"
    assert t.session_at_tile(4) is None  # only 4 tiles per page
    t.turn_page(1)
    assert t.session_at_tile(0).session_id == "e"
    assert t.session_at_tile(1) is None  # page 2 has one tile


def test_page_size_change_reflows():
    t = SessionTable(page_size=4)
    start(t, *"abcde")
    assert t.set_page_size(2) is True
    assert t.pages == 3
    assert [s.label for s in t.view().slots] == ["a", "b"]
    assert t.set_page_size(2) is False  # no change


def test_page_size_must_be_positive():
    with pytest.raises(ValueError):
        SessionTable(page_size=0)
    with pytest.raises(ValueError):
        SessionTable().set_page_size(0)


def test_view_wire_shapes():
    t = SessionTable(page_size=4)
    start(t, *"abcde")
    assert t.view().to_wire() == {
        "t": "view", "tiles": 4, "page": 0, "pages": 2, "attn": [0, 0],
    }
    assert t.view().slots[0].to_wire() == {
        "t": "slot", "i": 0, "agent": "claude", "state": WORKING,
        "reason": None, "label": "a",
    }


def test_tiles_are_indexed_by_screen_position_not_session():
    t = SessionTable(page_size=4)
    start(t, *"abcde")
    t.turn_page(1)
    assert t.view().slots[0].i == 0  # "e" is the first tile on page 2


# -- attention dots ------------------------------------------------------


def test_attention_marks_the_page_holding_a_waiting_session():
    t = SessionTable(page_size=4)
    start(t, *"abcde")
    t.apply(ev("e", "Notification", "permission_prompt"))  # page 2
    assert t.attention_by_page() == [0, 1]
    assert t.view().attn == [0, 1]


def test_attention_clears_when_the_session_moves_on():
    t = SessionTable(page_size=4)
    start(t, *"abcde")
    t.apply(ev("e", "Notification", "permission_prompt"))
    assert t.attention_by_page() == [0, 1]
    t.apply(ev("e", "PreToolUse"))
    assert t.attention_by_page() == [0, 0]


def test_offscreen_attention_change_forces_a_redraw():
    # The tile did not change -- the dot did. Without this the dot lies.
    t = SessionTable(page_size=4)
    start(t, *"abcde")
    assert t.apply(ev("e", "Notification", "permission_prompt")) is True


def test_offscreen_change_without_attention_still_needs_no_redraw():
    t = SessionTable(page_size=4)
    start(t, *"abcde")
    assert t.apply(ev("e", "Stop")) is False


def test_attention_has_one_entry_per_page():
    t = SessionTable(page_size=2)
    start(t, *"abcde")
    assert len(t.attention_by_page()) == t.pages == 3


def test_empty_table_has_no_attention():
    assert SessionTable().view().attn == [0]


# -- telling identical projects apart ------------------------------------


def test_two_sessions_in_one_project_get_distinct_labels():
    t = SessionTable()
    t.apply(ev("a", "SessionStart", cwd="/Users/x/code/agentdeck"))
    t.apply(ev("b", "SessionStart", cwd="/Users/x/other/agentdeck"))
    labels = [s.label for s in t.view().slots]
    assert labels == ["code/agentdeck", "other/agentdeck"]


def test_two_sessions_in_the_very_same_directory_fall_back_to_the_id():
    t = SessionTable()
    t.apply(ev("aaa111", "SessionStart", cwd="/Users/x/code/agentdeck"))
    t.apply(ev("bbb222", "SessionStart", cwd="/Users/x/code/agentdeck"))
    labels = [s.label for s in t.view().slots]
    assert labels == ["agentdeck#aaa", "agentdeck#bbb"]
    assert len(set(labels)) == 2


def test_unique_projects_keep_their_plain_names():
    t = SessionTable()
    t.apply(ev("a", "SessionStart", cwd="/x/agentdeck"))
    t.apply(ev("b", "SessionStart", cwd="/x/bestresume"))
    assert [s.label for s in t.view().slots] == ["agentdeck", "bestresume"]


def test_disambiguation_is_per_page():
    # Only what is on screen together needs telling apart.
    t = SessionTable(page_size=2)
    t.apply(ev("a", "SessionStart", cwd="/x/one/proj"))
    t.apply(ev("b", "SessionStart", cwd="/x/two/other"))
    t.apply(ev("c", "SessionStart", cwd="/x/three/proj"))
    assert [s.label for s in t.view().slots] == ["proj", "other"]


def test_a_session_keeps_the_name_it_started_with():
    # The agent's cwd moves as it works; the tile must not rename itself.
    t = SessionTable()
    t.apply(ev("a", "SessionStart", cwd="/x/agentdeck"))
    t.apply(ev("a", "PreToolUse", cwd="/x/agentdeck/firmware"))
    t.apply(ev("a", "PreToolUse", cwd="/x/agentdeck/daemon"))
    assert t.view().slots[0].label == "agentdeck"


def test_the_latest_cwd_is_still_tracked_for_focus():
    t = SessionTable()
    t.apply(ev("a", "SessionStart", cwd="/x/agentdeck"))
    t.apply(ev("a", "PreToolUse", cwd="/x/agentdeck/firmware"))
    assert t.get("a").cwd == "/x/agentdeck/firmware"  # focus wants where it is now
    assert t.get("a").label == "agentdeck"            # the name is where it began


def test_a_session_first_seen_mid_flight_takes_the_name_it_has_then():
    # Daemon restarted while a session was already running: the first cwd we
    # ever see is the best identity available.
    t = SessionTable()
    t.apply(ev("a", "PreToolUse", cwd="/x/agentdeck/firmware"))
    assert t.view().slots[0].label == "firmware"
