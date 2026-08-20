"""The approval broker.

These are the safety tests. The rule they all encode: the deck may shortcut a
decision the human would have made anyway, and may never invent one. Anything
that is not an explicit human "allow" must end up as `escalate`, which hands
the choice back to the terminal prompt.
"""

import threading
import time

import pytest

from agentdeckd.approvals import ALLOW, DENY, ESCALATE, ApprovalBroker
from agentdeckd.detail import MAX_APPROVE_CHARS, fits_on_screen, summarize_tool


@pytest.fixture
def broker():
    return ApprovalBroker(wait_s=0.2)


def open_one(broker, body="rm -rf /tmp/build", can_approve=True, session="s1"):
    return broker.open(session, "Bash", body, "/x/proj", can_approve)


# -- the safety rules ----------------------------------------------------


def test_silence_escalates_rather_than_approving(broker):
    pending = open_one(broker)
    started = time.monotonic()
    assert pending.wait(0.1) == ESCALATE
    assert time.monotonic() - started >= 0.1  # it really waited


def test_an_explicit_allow_is_honoured(broker):
    pending = open_one(broker)
    threading.Timer(0.02, lambda: broker.resolve(pending.id, ALLOW)).start()
    assert pending.wait(2) == ALLOW


def test_an_explicit_deny_is_honoured(broker):
    pending = open_one(broker)
    threading.Timer(0.02, lambda: broker.resolve(pending.id, DENY)).start()
    assert pending.wait(2) == DENY


def test_a_command_too_long_to_read_can_never_be_approved(broker):
    # The device is not offered an approve button in this case, but a stray or
    # replayed message must not slip past either.
    pending = open_one(broker, body="x" * (MAX_APPROVE_CHARS + 1), can_approve=False)
    broker.resolve(pending.id, ALLOW)
    assert pending.wait(1) == ESCALATE


def test_a_command_too_long_to_read_can_still_be_denied(broker):
    # Denying something you have not fully read is always safe.
    pending = open_one(broker, body="x" * (MAX_APPROVE_CHARS + 1), can_approve=False)
    broker.resolve(pending.id, DENY)
    assert pending.wait(1) == DENY


def test_a_bogus_decision_is_ignored(broker):
    pending = open_one(broker)
    assert broker.resolve(pending.id, "yes") is False
    assert broker.resolve(pending.id, "ALLOW") is False  # case matters
    assert pending.wait(0.05) == ESCALATE


def test_a_decision_for_an_unknown_request_is_ignored(broker):
    assert broker.resolve("p999", ALLOW) is False


def test_a_closed_request_cannot_be_answered(broker):
    # It already timed out and the session has moved on.
    pending = open_one(broker)
    broker.close(pending.id)
    assert broker.resolve(pending.id, ALLOW) is False


# -- bookkeeping ---------------------------------------------------------


def test_requests_get_distinct_ids(broker):
    assert open_one(broker).id != open_one(broker).id


def test_newest_request_for_a_session_wins(broker):
    old = open_one(broker, body="first")
    new = open_one(broker, body="second")
    assert broker.newest_for_session("s1").id == new.id
    broker.close(new.id)
    assert broker.newest_for_session("s1").id == old.id


def test_requests_are_scoped_to_their_session(broker):
    open_one(broker, session="s1")
    assert broker.newest_for_session("s2") is None


def test_closing_is_idempotent(broker):
    pending = open_one(broker)
    broker.close(pending.id)
    broker.close(pending.id)
    assert broker.get(pending.id) is None


# -- what the screen shows -----------------------------------------------


def test_bash_commands_are_shown_verbatim():
    # Bash is the tool whose approval carries real consequences, so it is not
    # summarised into something vaguer than what will actually run.
    assert summarize_tool("Bash", {"command": "rm -rf /tmp/x"}) == "rm -rf /tmp/x"


def test_file_tools_show_their_path():
    assert summarize_tool("Write", {"file_path": "/x/y.py", "content": "..."}) == "/x/y.py"


def test_unknown_tools_fall_back_to_their_input():
    assert "foo" in summarize_tool("Weird", {"foo": "bar"})


def test_missing_input_is_not_an_error():
    assert summarize_tool("Bash", None) == ""
    assert summarize_tool(None, {}) == "{}"


def test_screen_capacity_decides_what_can_be_approved():
    assert fits_on_screen("rm -rf /tmp/build") is True
    assert fits_on_screen("x" * (MAX_APPROVE_CHARS + 1)) is False
