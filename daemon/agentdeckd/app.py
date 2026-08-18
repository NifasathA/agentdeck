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

from .sessions import SessionTable
from .serial_link import SerialLink, open_serial_port
from .state import HookEvent

log = logging.getLogger(__name__)

DEFAULT_HOST = "127.0.0.1"
DEFAULT_HTTP_PORT = 8787
DEFAULT_SLOTS = 4  # 2x2 grid of tiles on the 240x240 panel
MAX_BRIGHTNESS = 30  # firmware clamps too; this is the daemon-side promise


class Deck:
    """Glue: hook events in, slot updates out. Owns the lock over the table."""

    def __init__(self, link: SerialLink, table: SessionTable, brightness: int = MAX_BRIGHTNESS):
        self.link = link
        self.table = table
        self.brightness = min(brightness, MAX_BRIGHTNESS)
        self._lock = threading.Lock()

    def handle_hook(self, event: HookEvent) -> Optional[dict]:
        if event.event == "SessionEnd":
            # Free the tile, and hand it to whichever session has been waiting
            # for one. Without this a slot is held forever by a dead session.
            with self._lock:
                update = self.table.release(event.session_id)
            if update is None:
                log.debug("%s SessionEnd (no slot held) %s", event.agent, event.session_id[:8])
                return None
            log.info(
                "%s SessionEnd -> slot %d now %s %s",
                event.agent, update.i, update.state, event.session_id[:8]
            )
            wire = update.to_wire()
            self.link.send(wire)
            return wire

        with self._lock:
            update = self.table.apply(event)
            session = self.table.get(event.session_id)
        # Log every hook, including the ones that change nothing. Without this a
        # session that never reaches the deck is indistinguishable from a hook
        # that never fired, which is exactly the case that needs debugging.
        state = session.state if session else "?"
        if update is not None:
            log.info(
                "%s %s -> %s [slot %d] %s %s",
                event.agent, event.event, state, update.i,
                event.session_id[:8], update.label or "(no label)"
            )
        elif session is not None and session.slot is None:
            log.info(
                "%s %s -> %s [NO SLOT: %d in use] %s",
                event.agent, event.event, state, self.table.capacity, event.session_id[:8]
            )
        else:
            log.debug("%s %s -> %s (no change) %s", event.agent, event.event, state,
                      event.session_id[:8])
        if update is None:
            return None
        wire = update.to_wire()
        self.link.send(wire)
        return wire

    def on_connect(self) -> None:
        """Called once per link establishment.

        `whoami` lives here and NOT in resync(): the device answers it with
        `hello`, and hello triggers a resync, so asking from inside resync is an
        infinite loop.
        """
        self.link.send({"t": "whoami"})
        self.resync()

    def resync(self) -> None:
        """Push config and every slot. Safe to call repeatedly."""
        self.link.send({"t": "cfg", "brightness": self.brightness})
        with self._lock:
            snapshot = self.table.snapshot()
        for update in snapshot:
            self.link.send(update.to_wire())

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
                    changed = self.table.set_capacity(slots)
                if changed:
                    log.info("capacity now %d to match the device", slots)
            self.resync()
        elif kind == "key":
            # Phase 0: keys are observed only. Focus/act lands in Phase 1.
            log.info("key %s %s", message.get("i"), message.get("press"))
        elif kind == "pong":
            log.debug("pong")
        else:
            log.debug("unhandled device message: %s", message)


def _hook_event(agent: str, payload: Dict[str, Any]) -> Optional[HookEvent]:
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
        event = _hook_event("claude", payload)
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
    slots = int(os.environ.get("AGENTDECK_SLOTS", DEFAULT_SLOTS))
    brightness = int(os.environ.get("AGENTDECK_BRIGHTNESS", MAX_BRIGHTNESS))

    table = SessionTable(capacity=slots)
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
