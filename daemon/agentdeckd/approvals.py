"""The approval broker: hold a blocked session while the deck waits for a thumb.

A `PermissionRequest` hook blocks its session and long-polls the daemon. If the
human answers on the device, the answer is returned and the tool proceeds or
does not. If anything at all goes wrong -- no answer, no device, no daemon --
the answer is `escalate`, which hands the decision back to the terminal prompt
the user would have got anyway.

That asymmetry is the whole safety design:

  * the deck can shortcut a decision you would have made yourself
  * the deck can never invent one, and silence is never consent
  * every path that is not an explicit human "allow" ends up somewhere safe

Verified against Claude Code 2.1.229: a timed-out hook does not block the call
and does not approve it -- it continues through the normal permission flow.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from typing import Dict, Optional

log = logging.getLogger(__name__)

ALLOW = "allow"
DENY = "deny"
ESCALATE = "escalate"

# How long a session is held. Well inside the 600s hook ceiling: this is how
# long you have to notice the deck and answer before it falls back to asking in
# the terminal, and a session frozen much longer than this is worse than a
# prompt you have to answer yourself.
DEFAULT_WAIT_S = 25.0


@dataclass
class Pending:
    """One blocked tool call, waiting for a human."""

    id: str
    session_id: str
    tool: Optional[str]
    body: str
    cwd: Optional[str]
    can_approve: bool  # false when the command is too long to read on screen
    _answered: threading.Event = field(default_factory=threading.Event)
    decision: str = ESCALATE

    def resolve(self, decision: str) -> None:
        if decision == ALLOW and not self.can_approve:
            # Defence in depth: the device is not offered an approve button in
            # this case, but a stray or replayed message must not slip through.
            log.warning("refusing allow for %s: too long to read on the device", self.id)
            decision = ESCALATE
        self.decision = decision
        self._answered.set()

    def wait(self, timeout: float) -> str:
        if not self._answered.wait(timeout):
            log.info("approval %s timed out -- escalating to the terminal", self.id)
            return ESCALATE
        return self.decision


class ApprovalBroker:
    """Registry of blocked tool calls. Thread-safe; hooks arrive on HTTP threads."""

    def __init__(self, wait_s: float = DEFAULT_WAIT_S) -> None:
        self.wait_s = wait_s
        self._lock = threading.Lock()
        self._pending: Dict[str, Pending] = {}
        self._counter = 0

    def open(
        self,
        session_id: str,
        tool: Optional[str],
        body: str,
        cwd: Optional[str],
        can_approve: bool,
    ) -> Pending:
        with self._lock:
            self._counter += 1
            pending = Pending(
                id=f"p{self._counter}",
                session_id=session_id,
                tool=tool,
                body=body,
                cwd=cwd,
                can_approve=can_approve,
            )
            self._pending[pending.id] = pending
        return pending

    def close(self, pending_id: str) -> None:
        with self._lock:
            self._pending.pop(pending_id, None)

    def get(self, pending_id: str) -> Optional[Pending]:
        with self._lock:
            return self._pending.get(pending_id)

    def newest_for_session(self, session_id: str) -> Optional[Pending]:
        with self._lock:
            for pending in reversed(list(self._pending.values())):
                if pending.session_id == session_id:
                    return pending
        return None

    def resolve(self, pending_id: str, decision: str) -> bool:
        """Answer a pending request. False if it is unknown or already gone."""
        pending = self.get(pending_id)
        if pending is None:
            log.info("decision for unknown request %s (already timed out?)", pending_id)
            return False
        if decision not in (ALLOW, DENY, ESCALATE):
            log.warning("ignoring bad decision %r", decision)
            return False
        pending.resolve(decision)
        return True

    def any_pending(self) -> Optional[Pending]:
        with self._lock:
            return next(iter(self._pending.values()), None)
