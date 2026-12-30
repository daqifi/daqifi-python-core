"""#326: on Windows the newer API's serial transport sets a 50 ms read
timeout after open, instead of 500 ms, so a slow stream read in large reads
is not delivered in half-second lumps. The timeout is set once, with the
open-time settings, never per read (pyserial's setter re-runs the Windows
port configuration, daqifi-python-test-suite#918). Other platforms keep
500 ms. Windows is simulated by giving the transport module a ``sys`` whose
platform is win32."""

import types

import pytest
import serial

from daqifi import transport as transport_mod
from daqifi.transport import (SerialStreamTransport, WIN_PORT_READ_TIMEOUT_S,
                              port_read_timeout)


def test_the_timeout_is_short_on_windows_only():
    assert WIN_PORT_READ_TIMEOUT_S == 0.05
    assert port_read_timeout(0.5, windows=True) == WIN_PORT_READ_TIMEOUT_S
    assert port_read_timeout(0.5, windows=False) == 0.5
    assert port_read_timeout(None, windows=False) is None


class _OpenedPort:
    """What the transport gets back from serial.Serial: records every read
    timeout it is given (the open value first)."""

    def __init__(self, **kwargs):
        self.timeouts = [kwargs.get("timeout")]
        self.dtr = self.rts = None
        self.is_open = True

    @property
    def timeout(self):
        return self.timeouts[-1]

    @timeout.setter
    def timeout(self, value):
        self.timeouts.append(value)

    def set_buffer_size(self, **kwargs):
        pass

    def close(self):
        self.is_open = False


@pytest.mark.parametrize("platform, expected", [
    ("win32", WIN_PORT_READ_TIMEOUT_S), ("linux", 0.5), ("darwin", 0.5)])
def test_the_transport_sets_the_read_timeout_once_after_open(
        monkeypatch, platform, expected):
    monkeypatch.setattr(transport_mod, "sys",
                        types.SimpleNamespace(platform=platform))
    opened = []
    monkeypatch.setattr(serial, "Serial",
                        lambda **k: opened.append(_OpenedPort(**k)) or opened[-1])
    transport = SerialStreamTransport("TEST-NOT-A-PORT")
    try:
        transport.connect()
        assert len(opened) == 1
        port = opened[0]
        assert port.timeout == expected
        assert len(port.timeouts) == 2      # the open value, then this one
    finally:
        transport.close()
