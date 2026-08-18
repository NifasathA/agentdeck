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

from fastapi import FastAPI, Request, Response

from . import actions
from .sessions import SessionTable
from .serial_link import SerialLink, open_serial_port
from .state import HookEvent

log = logging.getLogger(__name__)

DEFAULT_HOST = "127.0.0.1"
DEFAULT_HTTP_PORT = 8787
DEFAULT_PAGE_SIZE = 4  # tiles per screen; the device confirms it via hello
MAX_BRIGHTNESS = 30  # firmware clamps too; this is the daemon-side promise


class Deck:
    """Glue: hook events in, slot updates out. Owns the lock over the table."""

    def __init__(self, link: SerialLink, table: SessionTable, brightness: int = MAX_BRIGHTNESS):
        self.link = link
        self.table = table
        self.brightness = min(brightness, MAX_BRIGHTNESS)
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
        with self._lock:
            view = self.table.view()
        self.link.send(view.to_wire())
        for slot in view.slots:
            self.link.send(slot.to_wire())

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
            log.info(
                "key %s %s -> %s %s (term=%s tty=%s)",
                tile, message.get("press"), session.session_id[:8],
                session.label or "", session.term, session.tty,
            )
            # Focus off the serial reader thread: AppleScript can take a moment
            # and must never stall incoming device messages.
            actions.focus_async(session.term, session.tty, session.cwd)
        elif kind == "pong":
            log.debug("pong")
        else:
            log.debug("unhandled device message: %s", message)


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
        tty=tty or None,
        term=term or None,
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

    table = SessionTable(page_size=page_size)
    deck_holder: Dict[str, Deck] = {}
    link = SerialLink(
        open_port=lambda: open_serial_port(device),
        on_message=lambda msg: deck_holder["deck"].handle_device_message(msg),
        on_connect=lambda: deck_holder["deck"].on_connect(),
    )
    deck = Deck(link=link, table=table, brightness=brightness)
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
