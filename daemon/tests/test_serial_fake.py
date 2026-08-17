"""SerialLink driven against a loopback fake. No hardware, no pyserial."""

import json
import queue
import threading
import time

from agentdeckd.serial_link import SerialLink


class FakePort:
    """Minimal PortLike. `feed` queues a line for the reader thread."""

    def __init__(self):
        self.written = []
        self._lines = queue.Queue()
        self.closed = threading.Event()
        self.write_error = None

    # -- device side ---------------------------------------------------
    def feed(self, obj):
        self._lines.put((json.dumps(obj) + "\n").encode())

    def feed_raw(self, raw: bytes):
        self._lines.put(raw)

    def lines_written(self):
        return [json.loads(b) for b in self.written]

    # -- PortLike ------------------------------------------------------
    def readline(self) -> bytes:
        if self.closed.is_set():
            raise OSError("closed")
        try:
            return self._lines.get(timeout=0.05)
        except queue.Empty:
            return b""  # read timeout

    def write(self, data: bytes) -> int:
        if self.write_error:
            raise self.write_error
        self.written.append(data)
        return len(data)

    def close(self) -> None:
        self.closed.set()


def link_with(port, **kw):
    received = queue.Queue()
    link = SerialLink(lambda: port, on_message=received.put, retry_delay=0.01, **kw)
    return link, received


def wait_connected(link, timeout=2.0):
    deadline = time.monotonic() + timeout
    while not link.connected and time.monotonic() < deadline:
        time.sleep(0.005)
    assert link.connected, "link never connected"


def test_send_writes_one_json_line():
    port = FakePort()
    link, _ = link_with(port)
    link.start()
    try:
        wait_connected(link)
        assert link.send({"t": "slot", "i": 0, "state": "working"}) is True
    finally:
        link.stop()
    assert port.written[0].endswith(b"\n")
    assert port.lines_written() == [{"t": "slot", "i": 0, "state": "working"}]


def test_device_messages_reach_the_handler():
    port = FakePort()
    link, received = link_with(port)
    link.start()
    try:
        wait_connected(link)
        port.feed({"t": "hello", "fw": "0.1.0"})
        port.feed({"t": "key", "i": 0, "press": "short"})
        assert received.get(timeout=2)["t"] == "hello"
        assert received.get(timeout=2) == {"t": "key", "i": 0, "press": "short"}
    finally:
        link.stop()


def test_garbage_and_malformed_lines_are_ignored():
    port = FakePort()
    link, received = link_with(port)
    link.start()
    try:
        wait_connected(link)
        port.feed_raw(b"ESP-ROM boot garbage\n")
        port.feed_raw(b"{unterminated\n")
        port.feed([1, 2, 3])  # valid JSON, wrong shape
        port.feed({"no_t_key": 1})
        port.feed({"t": "pong"})
        assert received.get(timeout=2) == {"t": "pong"}  # only the good one survived
    finally:
        link.stop()


def test_send_without_device_returns_false_and_does_not_raise():
    def boom():
        raise OSError("no such device")

    link = SerialLink(boom, retry_delay=0.01)
    link.start()
    try:
        assert link.send({"t": "ping"}) is False
    finally:
        link.stop()


def test_write_failure_drops_the_device():
    port = FakePort()
    link, _ = link_with(port)
    link.start()
    try:
        wait_connected(link)
        port.write_error = OSError("cable yanked")
        assert link.send({"t": "ping"}) is False
        assert link.connected is False
    finally:
        link.stop()


def test_link_keeps_retrying_until_the_device_appears():
    ports = queue.Queue()
    good = FakePort()

    def flaky_open():
        if ports.qsize() < 3:
            ports.put(1)
            raise OSError("no such device")
        return good

    link = SerialLink(flaky_open, retry_delay=0.01)
    link.start()
    try:
        wait_connected(link)
        assert link.send({"t": "ping"}) is True
        assert good.lines_written() == [{"t": "ping"}]
    finally:
        link.stop()


def test_handler_exceptions_do_not_kill_the_reader():
    port = FakePort()
    seen = queue.Queue()

    def handler(msg):
        seen.put(msg)
        raise RuntimeError("handler bug")

    link = SerialLink(lambda: port, on_message=handler, retry_delay=0.01)
    link.start()
    try:
        wait_connected(link)
        port.feed({"t": "key", "i": 0, "press": "short"})
        assert seen.get(timeout=2)["t"] == "key"
        port.feed({"t": "key", "i": 0, "press": "long"})
        assert seen.get(timeout=2)["press"] == "long"
    finally:
        link.stop()


def test_on_connect_fires_once_the_port_opens():
    port = FakePort()
    calls = queue.Queue()
    link = SerialLink(lambda: port, on_connect=lambda: calls.put(1), retry_delay=0.01)
    link.start()
    try:
        wait_connected(link)
        assert calls.get(timeout=2) == 1
    finally:
        link.stop()


def test_on_connect_can_write_to_the_port():
    port = FakePort()
    link = SerialLink(
        lambda: port,
        on_connect=lambda: link.send({"t": "cfg", "brightness": 30}),
        retry_delay=0.01,
    )
    link.start()
    try:
        wait_connected(link)
        deadline = time.monotonic() + 2
        while not port.written and time.monotonic() < deadline:
            time.sleep(0.005)
        assert port.lines_written() == [{"t": "cfg", "brightness": 30}]
    finally:
        link.stop()


def test_on_connect_exception_does_not_kill_the_link():
    port = FakePort()
    received = queue.Queue()

    def boom():
        raise RuntimeError("resync bug")

    link = SerialLink(lambda: port, on_message=received.put, on_connect=boom, retry_delay=0.01)
    link.start()
    try:
        wait_connected(link)
        port.feed({"t": "pong"})
        assert received.get(timeout=2) == {"t": "pong"}
    finally:
        link.stop()


def test_stop_is_idempotent_and_closes_the_port():
    port = FakePort()
    link, _ = link_with(port)
    link.start()
    wait_connected(link)
    link.stop()
    link.stop()
    assert port.closed.is_set()
