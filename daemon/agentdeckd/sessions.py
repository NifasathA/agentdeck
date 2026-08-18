"""Session table: session id -> physical slot, plus per-session state.

Pure data structure. No I/O, no clock -- the caller supplies ordering by the
order in which it calls `apply`. The device never learns a session id; this is
the only place the mapping exists.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from .state import IDLE, HookEvent, next_state, reason_for


@dataclass(frozen=True)
class SlotUpdate:
    """Exactly the payload of a `slot` message, minus the `t` key."""

    i: int
    agent: str
    state: str
    reason: Optional[str] = None
    label: Optional[str] = None

    def to_wire(self) -> dict:
        return {
            "t": "slot",
            "i": self.i,
            "agent": self.agent,
            "state": self.state,
            "reason": self.reason,
            "label": self.label,
        }


@dataclass
class Session:
    session_id: str
    agent: str
    state: str = IDLE
    reason: Optional[str] = None
    label: Optional[str] = None
    slot: Optional[int] = None


def _label_for(event: HookEvent) -> Optional[str]:
    if event.label:
        return event.label
    if event.cwd:
        return os.path.basename(event.cwd.rstrip("/")) or None
    return None


class SessionTable:
    """Tracks live sessions and owns slot assignment.

    Sessions beyond `capacity` are still tracked but hold no slot; they are
    promoted in arrival order as slots free up. Phase 0 runs with capacity=1.
    """

    def __init__(self, capacity: int = 1) -> None:
        if capacity < 1:
            raise ValueError("capacity must be >= 1")
        self.capacity = capacity
        self._sessions: Dict[str, Session] = {}
        self._order: List[str] = []  # arrival order, used for promotion

    # -- queries ---------------------------------------------------------

    def get(self, session_id: str) -> Optional[Session]:
        return self._sessions.get(session_id)

    def slot_of(self, session_id: str) -> Optional[int]:
        s = self._sessions.get(session_id)
        return s.slot if s else None

    def session_at(self, slot: int) -> Optional[Session]:
        for s in self._sessions.values():
            if s.slot == slot:
                return s
        return None

    def snapshot(self) -> List[SlotUpdate]:
        """Every occupied slot, for re-sending after the device reboots."""
        out = []
        for i in range(self.capacity):
            s = self.session_at(i)
            if s is None:
                out.append(SlotUpdate(i=i, agent="generic", state=IDLE))
            else:
                out.append(
                    SlotUpdate(i=i, agent=s.agent, state=s.state, reason=s.reason, label=s.label)
                )
        return out

    def set_capacity(self, capacity: int) -> bool:
        """Resize the grid. Returns True if anything changed.

        Slots are reassigned in arrival order, so the longest-running sessions
        keep the screen and the overflow is deterministic rather than whatever
        the previous assignment happened to be.
        """
        if capacity < 1:
            raise ValueError("capacity must be >= 1")
        if capacity == self.capacity:
            return False
        self.capacity = capacity
        for index, session_id in enumerate(self._order):
            self._sessions[session_id].slot = index if index < capacity else None
        return True

    # -- mutation --------------------------------------------------------

    def apply(self, event: HookEvent) -> Optional[SlotUpdate]:
        """Fold one hook event in. Returns the update to push, or None.

        None means "nothing to show": either the state did not change, or the
        session holds no slot (overflow).
        """
        session = self._sessions.get(event.session_id)
        if session is None:
            session = Session(session_id=event.session_id, agent=event.agent)
            self._sessions[event.session_id] = session
            self._order.append(event.session_id)
            self._assign_free_slot(session)

        new_state = next_state(session.state, event)
        new_reason = reason_for(event)
        new_label = _label_for(event) or session.label

        unchanged = (
            new_state == session.state
            and new_reason == session.reason
            and new_label == session.label
        )
        session.state = new_state
        session.reason = new_reason
        session.label = new_label

        if session.slot is None or unchanged:
            return None
        return SlotUpdate(
            i=session.slot,
            agent=session.agent,
            state=session.state,
            reason=session.reason,
            label=session.label,
        )

    def release(self, session_id: str) -> Optional[SlotUpdate]:
        """Drop a session. Returns the update that blanks its slot, if it held one.

        A freed slot is handed to the oldest waiting session, so the returned
        update carries that session's state rather than `idle`.
        """
        session = self._sessions.pop(session_id, None)
        if session is None:
            return None
        self._order.remove(session_id)
        if session.slot is None:
            return None

        slot = session.slot
        successor = next(
            (self._sessions[sid] for sid in self._order if self._sessions[sid].slot is None),
            None,
        )
        if successor is None:
            return SlotUpdate(i=slot, agent=session.agent, state=IDLE)
        successor.slot = slot
        return SlotUpdate(
            i=slot,
            agent=successor.agent,
            state=successor.state,
            reason=successor.reason,
            label=successor.label,
        )

    def _assign_free_slot(self, session: Session) -> None:
        taken = {s.slot for s in self._sessions.values() if s.slot is not None}
        for i in range(self.capacity):
            if i not in taken:
                session.slot = i
                return
        session.slot = None
