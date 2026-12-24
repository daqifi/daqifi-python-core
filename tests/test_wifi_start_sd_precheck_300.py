"""#300: start_streaming() over WiFi while SD storage is on.

Firmware v3.10.0 refuses a stream START over WiFi while SD storage is on
(-221, firmware #1529). The refusal is only queued, so start_streaming() used
to report streaming while no frames came. It now reads SD:ENAble? on the idle
connection first and raises ConfigurationError, sending no START.

These run a real DaqifiStreamingDevice on a real TcpStreamTransport against a
loopback fake device, as test_sd_over_tcp does.
"""

import socket
import threading
import time

import pytest

from daqifi.devices import DaqifiStreamingDevice
from daqifi.exceptions import ConfigurationError
from daqifi.transport import TcpStreamTransport

START = "SYSTem:STReam:START"
SD_QUERY = "SYSTem:STORage:SD:ENAble?"


class _FakeDevice:
    """A loopback 'device' that answers SD:ENAble? with ``sd`` (None: no
    answer) and records every command."""

    def __init__(self, sd=b"1"):
        self.sd = sd
        self.commands = []
        self._server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._server.bind(("127.0.0.1", 0))
        self._server.listen(1)
        self.port = self._server.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        # One connection at a time, again after each closes (a reconnect).
        while True:
            try:
                conn, _ = self._server.accept()
            except OSError:
                return
            self._serve_one(conn)

    def _serve_one(self, conn):
        buf = b""
        with conn:
            while True:
                try:
                    data = conn.recv(4096)
                except OSError:
                    return
                if not data:
                    return
                buf += data
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    command = line.strip().decode(errors="replace")
                    self.commands.append(command)
                    if command == SD_QUERY and self.sd is not None:
                        conn.sendall(self.sd + b"\r\n")
                    elif command.startswith("SYSTem:ERRor?"):
                        conn.sendall(b'0,"No error"\r\n')

    def close(self):
        self._server.close()

    def sent(self, prefix):
        return [c for c in self.commands if c.startswith(prefix)]


@pytest.fixture
def device_on():
    made = []

    def _make(fake, firmware="3.10.0"):
        device = DaqifiStreamingDevice(
            name="tcp-test", transport=TcpStreamTransport("127.0.0.1", fake.port))
        device.connect()
        device._metadata.firmware_version = firmware
        made.append((device, fake))
        return device

    yield _make
    for device, fake in made:
        device.disconnect()
        fake.close()


def _settle(fake, prefix, timeout_s=2.0):
    """Wait until the fake has seen a command starting with ``prefix``."""
    deadline = time.monotonic() + timeout_s
    while not fake.sent(prefix) and time.monotonic() < deadline:
        time.sleep(0.01)


def test_sd_on_refuses_before_start(device_on) -> None:
    fake = _FakeDevice(sd=b"1")
    device = device_on(fake)
    with pytest.raises(ConfigurationError, match="SD storage is on"):
        device.start_streaming()
    time.sleep(0.2)
    assert fake.sent(SD_QUERY)
    assert not fake.sent(START)
    assert not device.is_streaming


def test_sd_on_message_names_the_remedy(device_on) -> None:
    fake = _FakeDevice(sd=b"1")
    device = device_on(fake)
    with pytest.raises(ConfigurationError) as info:
        device.start_streaming()
    text = str(info.value)
    assert "SYSTem:STORage:SD:ENAble 0" in text and "USB" in text


def test_prompted_reply_is_read(device_on) -> None:
    fake = _FakeDevice(sd=b"DAQIFI> 1")
    device = device_on(fake)
    with pytest.raises(ConfigurationError):
        device.start_streaming()
    assert not fake.sent(START)


def test_sd_off_starts(device_on) -> None:
    fake = _FakeDevice(sd=b"0")
    device = device_on(fake)
    device.start_streaming()
    _settle(fake, START)
    assert fake.sent(SD_QUERY) and fake.sent(START)
    assert device.is_streaming


@pytest.mark.parametrize("firmware", ["3.9.1", "", None])
def test_older_or_unknown_firmware_is_not_checked(device_on, firmware) -> None:
    # v3.9.x accepts the START with SD on; an unknown version is left as it
    # was before this check.
    fake = _FakeDevice(sd=b"1")
    device = device_on(fake, firmware=firmware)
    device.start_streaming()
    _settle(fake, START)
    assert not fake.sent(SD_QUERY)
    assert fake.sent(START)


def test_unanswered_query_lets_the_start_go_ahead(device_on) -> None:
    fake = _FakeDevice(sd=None)
    device = device_on(fake)
    device.start_streaming()
    _settle(fake, START)
    assert fake.sent(SD_QUERY) and fake.sent(START)


def test_not_checked_while_already_streaming(device_on) -> None:
    # A query now would share the link with the running stream.
    fake = _FakeDevice(sd=b"0")
    device = device_on(fake)
    device.start_streaming()
    _settle(fake, START)
    fake.sd = b"1"
    queries = len(fake.sent(SD_QUERY))
    device.start_streaming()
    time.sleep(0.2)
    assert len(fake.sent(SD_QUERY)) == queries
    assert len(fake.sent(START)) == 2


def test_not_checked_over_usb(device_on, monkeypatch) -> None:
    fake = _FakeDevice(sd=b"1")
    device = device_on(fake)
    monkeypatch.setattr(DaqifiStreamingDevice, "is_usb_connection",
                        property(lambda self: True))
    device.start_streaming()
    _settle(fake, START)
    assert not fake.sent(SD_QUERY)
    assert fake.sent(START)


def test_a_flag_left_from_an_earlier_connection_does_not_skip_it(device_on) -> None:
    # Audit round 1: is_streaming outlives a reconnect. A START on the old
    # connection must not skip the check on the new one, where the board may
    # have stopped and SD storage may be on.
    fake = _FakeDevice(sd=b"0")
    device = device_on(fake)
    device.start_streaming()
    _settle(fake, START)
    device.disconnect()
    device.connect()
    device._metadata.firmware_version = "3.10.0"
    fake.sd = b"1"
    starts = len(fake.sent(START))
    with pytest.raises(ConfigurationError, match="SD storage is on"):
        device.start_streaming()
    time.sleep(0.2)
    assert len(fake.sent(START)) == starts
