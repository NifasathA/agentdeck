"""agentdeckd: loopback HTTP for agent hooks, USB CDC out to the deck.

Phase 0 exposes one hook endpoint (`POST /claude`). /codex, /generic and the
approval broker at /decision are Phase 1-2 and deliberately absent.

Binds to 127.0.0.1 only. Nothing here is safe to expose; there is no auth,
because the only caller is a hook script on this machine.
"""

from __future__ import annotations

import logging
import os
import threading
from contextlib import asynccontextmanager
from typing import Any, Dict, Optional

from fastapi import Body, FastAPI, Request, Response

from . import actions, detail as detail_mod, project
from .approvals import ALLOW, DENY, ESCALATE, ApprovalBroker
from .sessions import SessionTable
from .serial_link import SerialLink, open_serial_port
from .state import HookEvent

log = logging.getLogger(__name__)

DEFAULT_HOST = "127.0.0.1"
DEFAULT_HTTP_PORT = 8787
DEFAULT_PAGE_SIZE = 4  # tiles per screen; the device confirms it via hello
MAX_BRIGHTNESS = 30  # firmware clamps too; this is the daemon-side promise
# How long a blocked session waits for a thumb before falling back to the
# terminal prompt.
#
# Three timeouts sit in a chain and MUST stay in this order:
#
#   daemon wait (120s)  <  hook curl (130s)  <  Claude Code hook timeout (140s)
#
# The daemon has to give up first. If it outlives the hook's curl, the deck
# goes on showing ALLOW/DENY for a request nobody is listening to any more --
# pressing ALLOW then flashes "ALLOWED" while the tool has already escalated to
# the terminal. Raising this without raising the other two reintroduces exactly
# that. See AGENTDECK_APPROVE_TIMEOUT in hooks/claude/approve.sh and `timeout`
# in hooks/claude/settings.sample.json.
# Two minutes: long enough to walk back to the desk, short enough that a
# session you have forgotten about does not sit frozen indefinitely.
#
# A long wait is not a safety risk -- the fallback was never "approve", it is
# "ask in the terminal" -- but it does freeze the session, which is why the
# deck shows it in amber the entire time.
DEFAULT_APPROVE_WAIT_S = 120.0
# Held back from the caller's own timeout, so the daemon always answers first.
CLIENT_WAIT_MARGIN_S = 5.0


class Deck:
    """Glue: hook events in, slot updates out. Owns the lock over the table."""

    def __init__(
        self,
        link: SerialLink,
        table: SessionTable,
        brightness: int = MAX_BRIGHTNESS,
        broker: Optional[ApprovalBroker] = None,
    ):
        self.link = link
        self.table = table
        self.brightness = min(brightness, MAX_BRIGHTNESS)
        self.broker = broker or ApprovalBroker()
        # Which session the screen is showing in detail, if any. While set, the
        # grid is not pushed -- the human is reading something.
        self.detail_session: Optional[str] = None
        self._lock = threading.Lock()

    def handle_hook(self, event: HookEvent) -> None:
        if event.event == "SessionEnd":
            with self._lock:
                changed = self.table.release(event.session_id)
                sessions, pages = len(self.table), self.table.pages
            if changed:
                log.info(
                    "%s SessionEnd %s -- %d session(s), %d page(s)",
                    event.agent, event.session_id[:8], sessions, pages
                )
                self.push_view()
            return

        with self._lock:
            changed = self.table.apply(event)
            session = self.table.get(event.session_id)
            pages, page = self.table.pages, self.table.page
            visible = self.table.session_at_tile
            on_screen = any(
                visible(i) is session for i in range(self.table.page_size)
            )
        # Log every hook, including ones that change nothing: a session that
        # never reaches the screen must not look like a hook that never fired.
        state = session.state if session else "?"
        where = f"page {page + 1}/{pages}" if on_screen else f"OFFSCREEN (page 1..{pages})"
        log.info(
            "%s %s -> %s [%s] %s %s",
            event.agent, event.event, state, where,
            event.session_id[:8], (session.label if session else None) or "(no label)"
        )
        if changed:
            self.push_view()

    def push_view(self) -> None:
        """Send the whole screen: layout first, then every visible tile.

        Cheap enough (at most 5 short lines) that diffing would be false
        economy, and the device skips redraws whose colour did not change.
        """
        if self.detail_session is not None:
            # Someone is reading a detail screen; do not yank it away because
            # an unrelated session changed colour.
            return
        with self._lock:
            view = self.table.view()
        self.link.send(view.to_wire())
        for slot in view.slots:
            self.link.send(slot.to_wire())

    def show_detail(self, session_id: str) -> bool:
        """Put one session on the whole screen. False if it is unknown."""
        with self._lock:
            session = self.table.get(session_id)
        if session is None:
            return False
        pending = self.broker.newest_for_session(session_id)
        if pending is not None:
            body, tool = pending.body, pending.tool
            actions_offered = "both" if pending.can_approve else "deny"
            pending_id = pending.id
        else:
            body = session.last_tool_text or ""
            tool = session.last_tool
            actions_offered = "none"
            pending_id = None
        self.detail_session = session_id
        self.link.send(
            detail_mod.detail_message(
                label=session.label,
                state=session.state,
                tool=tool,
                body=body,
                cwd=session.cwd,
                actions=actions_offered,
                pending_id=pending_id,
                prompt=session.last_prompt,
            )
        )
        return True

    def close_detail(self) -> None:
        self.detail_session = None
        self.push_view()

    def on_connect(self) -> None:
        """Called once per link establishment.

        `whoami` lives here and NOT in resync(): the device answers it with
        `hello`, and hello triggers a resync, so asking from inside resync is an
        infinite loop.
        """
        self.link.send({"t": "whoami"})
        self.resync()

    def resync(self) -> None:
        """Push config and the whole screen. Safe to call repeatedly."""
        self.link.send({"t": "cfg", "brightness": self.brightness})
        self.push_view()

    def _handle_decision(self, message: Dict[str, Any]) -> None:
        decision = message.get("d")
        pending_id = message.get("id")
        if decision not in (ALLOW, DENY):
            log.warning("ignoring device decision %r", decision)
            return
        if not isinstance(pending_id, str) or not pending_id:
            log.warning("device decision without a request id")
            return
        if self.broker.resolve(pending_id, decision):
            log.info("%s %s from the deck", decision.upper(), pending_id)
        self.close_detail()

    def handle_device_message(self, message: Dict[str, Any]) -> None:
        kind = message.get("t")
        if kind == "hello":
            log.info(
                "device hello: fw=%s display=%s slots=%s up=%ss -- resyncing",
                message.get("fw"),
                message.get("display"),
                message.get("slots"),
                round((message.get("up_ms") or 0) / 1000, 1),
            )
            # The device knows how many tiles it physically has; trust it over
            # our configuration, or slots past the end vanish with no symptom.
            slots = message.get("slots")
            if isinstance(slots, int) and slots >= 1:
                with self._lock:
                    changed = self.table.set_page_size(slots)
                if changed:
                    log.info("page size now %d to match the device", slots)
            self.resync()
        elif kind == "swipe":
            delta = message.get("d")
            if delta not in (1, -1):
                log.debug("bad swipe: %s", message)
                return
            with self._lock:
                changed = self.table.turn_page(delta)
                page, pages = self.table.page + 1, self.table.pages
            log.info("swipe %+d -> page %d/%d", delta, page, pages)
            if changed:
                self.push_view()
        elif kind == "key":
            # Tiles are screen positions, so resolve to the session now: the
            # same tile means a different session after a swipe.
            tile = message.get("i")
            with self._lock:
                session = self.table.session_at_tile(tile) if isinstance(tile, int) else None
            if session is None:
                log.info("key %s %s -- empty tile", tile, message.get("press"))
                return
            press = message.get("press")
            log.info(
                "key %s %s -> %s %s (term=%s tty=%s)",
                tile, press, session.session_id[:8],
                session.label or "", session.term, session.tty,
            )
            if press == "long":
                # Long press is the shortcut to the terminal itself. Focus runs
                # on its own thread: AppleScript can take a moment and must
                # never stall incoming device messages.
                actions.focus_async(session.term, session.tty, session.cwd)
            else:
                self.show_detail(session.session_id)
        elif kind == "back":
            if self.detail_session is not None:
                log.info("back to the grid")
                self.close_detail()
        elif kind == "decision":
            self._handle_decision(message)
        elif kind == "focus":
            with self._lock:
                session = self.table.get(self.detail_session) if self.detail_session else None
            if session is not None:
                actions.focus_async(session.term, session.tty, session.cwd)
        elif kind == "rxdrop":
            log.error(
                "device dropped an oversized line (limit %s bytes) -- a message "
                "the daemon sent was too long and simply vanished",
                message.get("max"),
            )
        elif kind == "pong":
            log.debug("pong")
        else:
            log.debug("unhandled device message: %s", message)


def _decision_name(raw: Any) -> Optional[str]:
    return raw if raw in (ALLOW, DENY, ESCALATE) else None


def _hook_event(
    agent: str, payload: Dict[str, Any], tty: Optional[str] = None, term: Optional[str] = None
) -> Optional[HookEvent]:
    """Normalize a raw hook payload. None if it is unusable."""
    session_id = payload.get("session_id")
    name = payload.get("hook_event_name")
    if not isinstance(session_id, str) or not isinstance(name, str):
        return None
    return HookEvent(
        agent=agent,
        session_id=session_id,
        event=name,
        source=payload.get("source") if isinstance(payload.get("source"), str) else None,
        cwd=payload.get("cwd") if isinstance(payload.get("cwd"), str) else None,
        # Name the session for its project, not for whichever subdirectory the
        # agent is in at the moment the daemon first hears about it.
        label=project.project_label(payload.get("cwd")),
        tty=tty or None,
        term=term or None,
        tool=payload.get("tool_name") if isinstance(payload.get("tool_name"), str) else None,
        tool_text=detail_mod.summarize_tool(
            payload.get("tool_name"), payload.get("tool_input")
        ) or None,
        prompt=payload.get("prompt") if isinstance(payload.get("prompt"), str) else None,
    )


def create_app(deck: Deck, start_link: bool = True) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if start_link:
            deck.link.start()
        yield
        if start_link:
            deck.link.stop()

    app = FastAPI(title="agentdeckd", version="0.1.0", lifespan=lifespan)

    @app.get("/healthz")
    async def healthz():
        return {"ok": True, "device": deck.link.connected}

    @app.post("/decision")
    def decision(request: Request, payload: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
        """Blocking approval. Held open while the deck waits for a thumb.

        Defined with `def`, not `async def`, so FastAPI runs it in a worker
        thread and it can block without stalling the event loop.

        Every path that is not an explicit human "allow" returns `escalate`,
        which hands the decision back to the terminal prompt the user would
        have seen anyway. Silence is never consent.
        """
        session_id = payload.get("session_id")
        if not isinstance(session_id, str):
            return {"decision": ESCALATE, "reason": "no session id"}

        tool = payload.get("tool_name") if isinstance(payload.get("tool_name"), str) else None
        body = detail_mod.summarize_tool(tool, payload.get("tool_input"))
        cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else None
        can_approve = detail_mod.fits_on_screen(body)

        if not deck.link.connected:
            # No deck to ask. Do not hold the session up.
            return {"decision": ESCALATE, "reason": "deck not connected"}

        # Make sure the session exists so the detail screen has a label.
        deck.handle_hook(
            HookEvent(
                agent="claude", session_id=session_id, event="Notification",
                source="permission_prompt", cwd=cwd, tool=tool, tool_text=body,
                tty=request.query_params.get("tty"),
                term=request.query_params.get("term"),
            )
        )

        # The caller tells us how long it will wait. Hold the request for less
        # than that, always: if the daemon outlives the hook's curl, the deck
        # goes on offering ALLOW/DENY for a request nobody is listening to, and
        # pressing ALLOW flashes success while the tool has already escalated.
        # Enforced here rather than left to three numbers staying in sync.
        wait_s = deck.broker.wait_s
        client_wait = request.query_params.get("wait")
        if client_wait:
            try:
                margin = max(1.0, float(client_wait) - CLIENT_WAIT_MARGIN_S)
                if margin < wait_s:
                    log.info("holding %.0fs, not %.0fs: the caller waits %ss",
                             margin, wait_s, client_wait)
                wait_s = min(wait_s, margin)
            except ValueError:
                log.debug("ignoring bad wait=%r", client_wait)

        pending = deck.broker.open(session_id, tool, body, cwd, can_approve)
        log.info(
            "approval %s: %s %s (%s)",
            pending.id, tool, body[:60].replace("\n", " "),
            "approvable" if can_approve else "TOO LONG TO READ -- deny only",
        )
        deck.show_detail(session_id)
        try:
            decision = pending.wait(wait_s)
        finally:
            deck.broker.close(pending.id)
            if deck.detail_session == session_id:
                deck.close_detail()
        log.info("approval %s -> %s", pending.id, decision)
        return {"decision": decision, "reason": f"agentdeck: {decision}"}

    @app.post("/claude", status_code=204)
    async def claude_hook(request: Request) -> Response:
        # Hooks are fire-and-forget: answer 204 whatever the payload looks like.
        try:
            payload = await request.json()
        except Exception:
            return Response(status_code=204)
        if not isinstance(payload, dict):
            return Response(status_code=204)
        event = _hook_event(
            "claude", payload,
            tty=request.query_params.get("tty"),
            term=request.query_params.get("term"),
        )
        if event is None:
            log.debug("unusable claude payload: %s", payload)
            return Response(status_code=204)
        try:
            deck.handle_hook(event)
        except Exception:
            log.exception("failed to handle %s", event.event)
        return Response(status_code=204)

    return app


def build_default_deck() -> Deck:
    # Unset is the normal case: the port is found by USB vendor id at every
    # connect attempt, so a replug onto a different tty just works.
    device = os.environ.get("AGENTDECK_DEVICE") or None
    page_size = int(os.environ.get("AGENTDECK_SLOTS", DEFAULT_PAGE_SIZE))
    brightness = int(os.environ.get("AGENTDECK_BRIGHTNESS", MAX_BRIGHTNESS))

    wait_s = float(os.environ.get("AGENTDECK_APPROVE_WAIT", DEFAULT_APPROVE_WAIT_S))
    table = SessionTable(page_size=page_size)
    deck_holder: Dict[str, Deck] = {}
    link = SerialLink(
        open_port=lambda: open_serial_port(device),
        on_message=lambda msg: deck_holder["deck"].handle_device_message(msg),
        on_connect=lambda: deck_holder["deck"].on_connect(),
    )
    deck = Deck(link=link, table=table, brightness=brightness, broker=ApprovalBroker(wait_s))
    deck_holder["deck"] = deck
    return deck


def main() -> None:
    import uvicorn

    logging.basicConfig(
        level=os.environ.get("AGENTDECK_LOG", "INFO").upper(),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    port = int(os.environ.get("AGENTDECK_HTTP_PORT", DEFAULT_HTTP_PORT))
    uvicorn.run(create_app(build_default_deck()), host=DEFAULT_HOST, port=port, log_level="warning")


if __name__ == "__main__":
    main()
