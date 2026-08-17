"""USB CDC link to the device: newline-delimited JSON in both directions.

The link owns a reader thread and reconnects on its own. It never raises at the
caller: a missing or unplugged device degrades to "sends are dropped", because a
dead cable must not take the daemon (or the agent) down with it.

Testability: the port is injected as a factory returning any object with
`readline() -> bytes`, `write(bytes) -> int` and `close()`. `tests/test_serial_fake.py`
drives the whole class through a loopback fake, so CI needs no hardware.
"""

from __future__ import annotations

import json
import logging
import threading
from typing import Any, Callable, Dict, Optional, Protocol

log = logging.getLogger(__name__)

MAX_LINE = 4096


class PortLike(Protocol):
    def readline(self) -> bytes: ...
    def write(self, data: bytes) -> int: ...
    def close(self) -> None: ...


def open_serial_port(device: str, baud: int = 115200, timeout: float = 0.5):
    """Default port factory. Imported lazily so tests never touch pyserial."""
    import serial  # noqa: PLC0415 -- optional at import time on purpose

    return serial.Serial(device, baud, timeout=timeout)


class SerialLink:
    def __init__(
        self,
        open_port: Callable[[], PortLike],
        on_message: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_connect: Optional[Callable[[], None]] = None,
        retry_delay: float = 2.0,
    ) -> None:
        self._open_port = open_port
        self._on_message = on_message
        self._on_connect = on_connect
        self._retry_delay = retry_delay
        self._port: Optional[PortLike] = None
        self._write_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # -- lifecycle -------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="serial-link", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        self._close_port()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None

    @property
    def connected(self) -> bool:
        return self._port is not None

    # -- tx --------------------------------------------------------------

    def send(self, message: Dict[str, Any]) -> bool:
        """Write one JSON line. Returns False if the device is not there."""
        port = self._port
        if port is None:
            log.debug("drop %s: no device", message.get("t"))
            return False
        line = (json.dumps(message, separators=(",", ":")) + "\n").encode("ascii", "replace")
        try:
            with self._write_lock:
                port.write(line)
            return True
        except Exception as exc:  # pragma: no cover - exercised via fake in tests
            log.warning("write failed, dropping device: %s", exc)
            self._close_port()
            return False

    # -- rx --------------------------------------------------------------

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._port = self._open_port()
            except Exception as exc:
                log.debug("device not available: %s", exc)
                self._stop.wait(self._retry_delay)
                continue
            log.info("device connected")
            # Resync here rather than waiting for the device to announce itself:
            # on the S3's USB-Serial/JTAG peripheral the firmware cannot detect
            # that a host attached, so `hello` only ever arrives at boot.
            if self._on_connect is not None:
                try:
                    self._on_connect()
                except Exception:
                    log.exception("on_connect handler raised")
            try:
                self._read_loop()
            except Exception as exc:
                log.info("device link lost: %s", exc)
            self._close_port()
            if not self._stop.is_set():
                self._stop.wait(self._retry_delay)

    def _read_loop(self) -> None:
        port = self._port
        assert port is not None
        while not self._stop.is_set():
            raw = port.readline()
            if raw is None:
                raise OSError("port closed")
            if not raw:
                continue  # read timeout, not a disconnect
            self._dispatch(raw)

    def _dispatch(self, raw: bytes) -> None:
        if len(raw) > MAX_LINE:
            log.warning("oversized line dropped (%d bytes)", len(raw))
            return
        try:
            message = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            log.debug("non-JSON line from device: %r", raw[:120])
            return
        if not isinstance(message, dict) or "t" not in message:
            log.debug("malformed device message: %r", message)
            return
        if self._on_message is None:
            return
        try:
            self._on_message(message)
        except Exception:
            log.exception("device message handler raised")

    def _close_port(self) -> None:
        port, self._port = self._port, None
        if port is None:
            return
        try:
            port.close()
        except Exception:
            pass
