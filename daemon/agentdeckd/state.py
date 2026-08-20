"""Pure event -> state mapping.

No I/O, no globals, no clock. Everything here is a function of its arguments so
the whole file is trivially unit-testable. Phase 0 covers Claude Code only.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

IDLE = "idle"
WORKING = "working"
WAITING = "waiting"
APPROVAL = "approval"
DONE = "done"
ERROR = "error"

STATES = frozenset({IDLE, WORKING, WAITING, APPROVAL, DONE, ERROR})

# Notification `source` values that mean "the agent is blocked on the human".
# Verified against Claude Code 2.1.229 hook docs; see hooks/VERSIONS.md.
WAITING_SOURCES = frozenset({"permission_prompt", "idle_prompt"})

# Claude Code hook events that mean "the agent is executing".
WORKING_EVENTS = frozenset({"SessionStart", "UserPromptSubmit", "PreToolUse"})


@dataclass(frozen=True)
class HookEvent:
    """A normalized hook delivery, independent of which agent produced it."""

    agent: str
    session_id: str
    event: str
    source: Optional[str] = None
    label: Optional[str] = None
    cwd: Optional[str] = None
    # Where the session lives, captured by the hook shim (payloads omit it).
    tty: Optional[str] = None
    term: Optional[str] = None
    # What the session is doing, for the detail screen.
    tool: Optional[str] = None
    tool_text: Optional[str] = None
    # The user's own words for what this session is doing. Exact, free, and
    # incapable of inventing anything -- unlike a generated summary.
    prompt: Optional[str] = None


def next_state(current: str, event: HookEvent) -> str:
    """Return the state a session should be in after `event`.

    `current` is the session's present state. Unrecognized events leave the
    state untouched rather than guessing -- an unknown hook must never blank a
    live indicator.
    """
    if event.event in WORKING_EVENTS:
        return WORKING
    if event.event == "Notification":
        if event.source in WAITING_SOURCES:
            return WAITING
        return current
    if event.event == "Stop":
        return DONE
    return current


def reason_for(event: HookEvent) -> Optional[str]:
    """The `reason` field to ship with a slot update, or None."""
    if event.event == "Notification":
        return event.source
    return None
