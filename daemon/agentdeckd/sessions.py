"""Session table: which sessions exist, and which are on screen right now.

Pure data structure. No I/O, no clock -- ordering comes from the order the
caller calls `apply`. The device never learns a session id; it is told only how
many tiles to draw and what colour each one is.

Sessions are held in arrival order and shown `page_size` at a time. Everything
about paging lives here rather than in firmware, so the device stays a dumb
surface: it renders a page and reports swipes, nothing more.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Dict, List, Optional

from .state import APPROVAL, IDLE, WAITING, HookEvent, next_state, reason_for

DEFAULT_PAGE_SIZE = 4

# States that mean "a human is needed here". These drive the page dots, so an
# off-screen session that is blocked can still announce itself.
ATTENTION_STATES = frozenset({WAITING, APPROVAL})


@dataclass(frozen=True)
class SlotUpdate:
    """Exactly the payload of a `slot` message, minus the `t` key.

    `i` is a position on the *current page*, not a session identity.
    """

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


@dataclass(frozen=True)
class View:
    """What the screen should look like: layout, page position, and tiles."""

    tiles: int
    page: int
    pages: int
    slots: List[SlotUpdate]
    attn: List[int]  # per page: 1 if any session on it needs the human

    def to_wire(self) -> dict:
        return {
            "t": "view",
            "tiles": self.tiles,
            "page": self.page,
            "pages": self.pages,
            "attn": self.attn,
        }


@dataclass
class Session:
    session_id: str
    agent: str
    state: str = IDLE
    reason: Optional[str] = None
    label: Optional[str] = None
    cwd: Optional[str] = None
    tty: Optional[str] = None
    term: Optional[str] = None
    last_tool: Optional[str] = None
    last_tool_text: Optional[str] = None
    last_prompt: Optional[str] = None


def _label_for(event: HookEvent) -> Optional[str]:
    if event.label:
        return event.label
    if event.cwd:
        return os.path.basename(event.cwd.rstrip("/")) or None
    return None


class SessionTable:
    def __init__(self, page_size: int = DEFAULT_PAGE_SIZE) -> None:
        if page_size < 1:
            raise ValueError("page_size must be >= 1")
        self.page_size = page_size
        self.page = 0
        self._sessions: Dict[str, Session] = {}
        self._order: List[str] = []  # arrival order

    # -- queries ---------------------------------------------------------

    def get(self, session_id: str) -> Optional[Session]:
        return self._sessions.get(session_id)

    def __len__(self) -> int:
        return len(self._sessions)

    @property
    def pages(self) -> int:
        """At least 1, so an empty deck still has a page to show."""
        if not self._order:
            return 1
        return (len(self._order) + self.page_size - 1) // self.page_size

    def sessions_on_page(self, page: Optional[int] = None) -> List[Session]:
        page = self.page if page is None else page
        start = page * self.page_size
        return [self._sessions[sid] for sid in self._order[start : start + self.page_size]]

    def session_at_tile(self, tile: int) -> Optional[Session]:
        """Which session a given on-screen tile belongs to. Used for key presses."""
        on_page = self.sessions_on_page()
        return on_page[tile] if 0 <= tile < len(on_page) else None

    def attention_by_page(self) -> List[int]:
        """1 per page that holds a session needing the human.

        This is what makes an off-screen `waiting` visible at all: without it
        you would have to swipe around hunting for the session that is blocked.
        """
        return [
            int(any(s.state in ATTENTION_STATES for s in self.sessions_on_page(p)))
            for p in range(self.pages)
        ]

    @staticmethod
    def _distinct_labels(sessions: List[Session]) -> List[str]:
        """Labels that tell the tiles apart.

        Two sessions in one project would otherwise render identically, which
        makes the deck actively misleading: you cannot tell which tile is which
        session, and tapping picks one of them at random as far as you can see.
        Qualify with the parent directory first, and fall back to a fragment of
        the session id when even that matches.
        """
        base = [(s.label or "") for s in sessions]
        out = list(base)
        for i, session in enumerate(sessions):
            if base.count(base[i]) < 2:
                continue
            parent = os.path.basename(os.path.dirname((session.cwd or "").rstrip("/")))
            out[i] = f"{parent}/{base[i]}" if parent else base[i]
        # Still ambiguous means the same directory twice: nothing about the
        # project can separate them, so use the session itself. Count from a
        # snapshot -- renaming one entry in place makes the next look unique.
        still_clashing = {label for label in out if out.count(label) > 1}
        for i, session in enumerate(sessions):
            if out[i] in still_clashing:
                out[i] = f"{base[i]}#{session.session_id[:3]}"
        return out

    def view(self) -> View:
        """The full description of the current screen."""
        on_page = self.sessions_on_page()
        if not on_page:
            # Nothing running: one idle tile, rather than a blank screen that
            # would be indistinguishable from a dead device.
            return View(
                tiles=1, page=0, pages=1,
                slots=[SlotUpdate(i=0, agent="generic", state=IDLE)], attn=[0],
            )
        labels = self._distinct_labels(on_page)
        slots = [
            SlotUpdate(i=i, agent=s.agent, state=s.state, reason=s.reason, label=labels[i])
            for i, s in enumerate(on_page)
        ]
        return View(
            tiles=len(on_page), page=self.page, pages=self.pages,
            slots=slots, attn=self.attention_by_page(),
        )

    # -- mutation --------------------------------------------------------

    def apply(self, event: HookEvent) -> bool:
        """Fold one hook event in. Returns True if the screen needs redrawing."""
        session = self._sessions.get(event.session_id)
        is_new = session is None
        if session is None:
            session = Session(session_id=event.session_id, agent=event.agent)
            self._sessions[event.session_id] = session
            self._order.append(event.session_id)

        old_state = session.state
        new_state = next_state(session.state, event)
        new_reason = reason_for(event)
        # A session is named for where it started, not where it happens to be.
        # The agent's cwd moves as it works -- one `cd` into a subdirectory and
        # the tile you had learned to recognise renames itself. `cwd` below
        # still tracks the latest, because focusing a window wants the current
        # location; only the name is pinned.
        new_label = session.label or _label_for(event)
        changed = (
            new_state != session.state
            or new_reason != session.reason
            or new_label != session.label
        )
        session.state, session.reason, session.label = new_state, new_reason, new_label
        # Keep the newest terminal we were told about: a session that moves
        # window (tmux, a reattached shell) should still be focusable.
        if event.tool:
            session.last_tool = event.tool
            session.last_tool_text = event.tool_text
        if event.prompt:
            session.last_prompt = event.prompt
        session.cwd = event.cwd or session.cwd
        session.tty = event.tty or session.tty
        session.term = event.term or session.term

        # A new session can change the layout or page count even when it is not
        # itself visible. And an off-screen session entering or leaving an
        # attention state changes that page's dot, so the screen must redraw
        # even though no tile did -- otherwise the dot silently lies.
        if is_new:
            return True
        if not changed:
            return False
        return self._is_visible(event.session_id) or self._attention_changed(
            old_state, new_state
        )

    def release(self, session_id: str) -> bool:
        """Drop a session. Returns True if the screen needs redrawing."""
        if session_id not in self._sessions:
            return False
        del self._sessions[session_id]
        self._order.remove(session_id)
        self._clamp_page()
        return True

    def set_page(self, page: int) -> bool:
        """Jump to a page. Out-of-range values are clamped, not errors."""
        page = max(0, min(page, self.pages - 1))
        if page == self.page:
            return False
        self.page = page
        return True

    def turn_page(self, delta: int) -> bool:
        """Swipe. Wraps around, so you can always get back with one more swipe."""
        if self.pages <= 1:
            return False
        return self.set_page((self.page + delta) % self.pages)

    def set_page_size(self, page_size: int) -> bool:
        if page_size < 1:
            raise ValueError("page_size must be >= 1")
        if page_size == self.page_size:
            return False
        self.page_size = page_size
        self._clamp_page()
        return True

    # -- internals -------------------------------------------------------

    @staticmethod
    def _attention_changed(old_state: str, new_state: str) -> bool:
        return (old_state in ATTENTION_STATES) != (new_state in ATTENTION_STATES)

    def _is_visible(self, session_id: str) -> bool:
        start = self.page * self.page_size
        return session_id in self._order[start : start + self.page_size]

    def _clamp_page(self) -> None:
        if self.page > self.pages - 1:
            self.page = self.pages - 1
