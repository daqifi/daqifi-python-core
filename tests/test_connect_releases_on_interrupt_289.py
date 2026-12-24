"""#289: connect() releases its port on ANY exception, BaseException included,
and re-raises the exception unchanged.

``NyquistDevice.connect()`` opens the port exclusively, writes
``SYSTem:ECHO -1``, and then identifies and sets up the session. Before this
fix, the only cleanup on either side was narrower than ``BaseException``:
- ``SerialInterface.open()`` released the handle on
  ``(SerialException, OSError)``;
- ``NyquistDevice._connect`` closed it on ``Exception``.

A ``KeyboardInterrupt`` is neither. It passed straight through with the port
still open. connect() had returned no device, so the caller had nothing to
close, and the exclusive open meant nothing could reopen the path while the
interrupted frame was alive. The daqifi-python-test-suite's echo hand-back
(daqifi/daqifi-python-test-suite#767) depends on being able to reopen it.

Pinned here, device-free, at every stage that holds an open handle before
connect() returns:
- the settle and the ``SYSTem:ECHO -1`` write inside open();
- the ``*IDN?``;
- channel setup;
- the best-effort ``SYSInfoPB?`` metadata query.

The release on an interrupt writes NOTHING. In particular it does not write
the ``SYSTem:ECHO 1`` that close() sends: the caller asked to stop. An
ordinary exception keeps its existing path, close() and a
``DAQiFiConnectionError``, and that is pinned too.
"""

import pytest

from daqifi._internal import comm as comm_mod
from daqifi.device import NyquistDevice
from daqifi.exceptions import ConnectionError as DAQiFiConnectionError
from tests.test_connect_verify_and_bounded_close_259 import _iface, _Port

ECHO_OFF = b"SYSTem:ECHO -1\r\n"
ECHO_ON = b"SYSTem:ECHO 1\r\n"
#: #299: connect() asks *IDN?;:STATus:OPERation:CONDition? before the echo setter
#: (a quiet port, so no STOP). What open() writes on an idle board.
OPEN_WRITES = [b"*IDN?;:STATus:OPERation:CONDition?\r\n", ECHO_OFF]


class _RaisingPort(_Port):
    """A healthy port that raises ``exc`` on the first write starting with
    ``trigger``. The write is logged before it raises, as a real write that
    was interrupted part-way may already have left the host."""

    def __init__(self, trigger, exc):
        super().__init__()
        self._trigger = trigger
        self._exc = exc

    def write(self, data):
        n = super().write(data)
        if self._trigger is not None and bytes(data).startswith(self._trigger):
            trigger, self._trigger = self._trigger, None
            raise self._exc
        return n


def _connect(monkeypatch, port):
    monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: port)
    return NyquistDevice.connect("FAKEPORT")


def _canned_idn(monkeypatch):
    """Answer *IDN? without device I/O, so a later stage can be reached."""
    monkeypatch.setattr(
        comm_mod.SerialInterface, "send_query",
        lambda self, query, delay=0.1: "DAQiFi,Nq1,0,test")


INTERRUPTS = [KeyboardInterrupt, SystemExit, GeneratorExit]


# ===================================================================== 1
# The issue's reproduction: an interrupt on the *IDN? after SYSTem:ECHO -1
# =====================================================================

@pytest.mark.parametrize("exc_type", INTERRUPTS)
def test_an_interrupt_on_idn_releases_the_port_and_propagates(
        monkeypatch, exc_type):
    """⛔ FAILS before #289: the interrupt passes `except Exception`, so
    close() is never called and the port stays open."""
    exc = exc_type()
    port = _RaisingPort(b"*IDN?\r", exc)   # not the state query (#299)
    with pytest.raises(exc_type) as info:
        _connect(monkeypatch, port)
    assert info.value is exc, "the exception was replaced, not re-raised"
    assert port.closed == 1, "close() calls %d, want 1" % port.closed
    assert port.is_open is False
    # Nothing is written after the interrupt -- no SYSTem:ECHO 1.
    assert port.written[:2] == OPEN_WRITES
    assert port.written[-1].startswith(b"*IDN?\r")
    assert ECHO_ON not in port.written


def test_an_ordinary_exception_on_idn_keeps_its_existing_path(monkeypatch):
    """The behaviour from before #289, pinned so it does not drift. An
    ordinary exception is translated to DAQiFiConnectionError, and the port
    is CLOSED -- through close(), so SYSTem:ECHO 1 is written -- once."""
    port = _RaisingPort(b"*IDN?\r", ValueError("boom"))
    with pytest.raises(DAQiFiConnectionError) as info:
        _connect(monkeypatch, port)
    assert "boom" in str(info.value)
    assert port.closed == 1
    assert port.is_open is False
    assert port.written[-1] == ECHO_ON


# ===================================================================== 2
# Every later stage that holds the handle
# =====================================================================

@pytest.mark.parametrize("exc_type", INTERRUPTS)
def test_an_interrupt_in_channel_setup_releases_the_port(
        monkeypatch, exc_type):
    _canned_idn(monkeypatch)
    exc = exc_type()

    def _boom(self):
        raise exc
    monkeypatch.setattr(NyquistDevice, "_initialize_channels", _boom)
    port = _Port()
    with pytest.raises(exc_type) as info:
        _connect(monkeypatch, port)
    assert info.value is exc
    assert port.closed == 1
    assert port.written == OPEN_WRITES


@pytest.mark.parametrize("exc_type", INTERRUPTS)
def test_an_interrupt_in_the_metadata_query_releases_the_port(
        monkeypatch, exc_type):
    """refresh_metadata is best-effort and swallows a short list of failures.
    An interrupt is not on that list, and must still release the port."""
    _canned_idn(monkeypatch)
    exc = exc_type()

    def _boom(self, timeout=2.0):
        raise exc
    monkeypatch.setattr(NyquistDevice, "refresh_metadata", _boom)
    port = _Port()
    with pytest.raises(exc_type) as info:
        _connect(monkeypatch, port)
    assert info.value is exc
    assert port.closed == 1
    assert port.written == OPEN_WRITES


# ===================================================================== 3
# Inside open(): the echo-disable write, and the settle before it
# =====================================================================

@pytest.mark.parametrize("exc_type", INTERRUPTS)
def test_open_releases_the_port_on_an_interrupt_in_the_echo_disable(
        monkeypatch, exc_type):
    """⛔ FAILS before #289: open() closed the port on
    (SerialException, OSError) only. Driven on SerialInterface directly,
    because open() has callers besides connect() (discovery, the context
    manager), and they hold no handle until open() returns."""
    exc = exc_type()
    port = _RaisingPort(b"SYSTem:ECHO -1", exc)
    iface = _iface(monkeypatch, port)
    with pytest.raises(exc_type) as info:
        iface.open()
    assert info.value is exc
    assert port.closed == 1
    assert iface.is_open() is False
    assert iface._serial is None
    assert iface.last_open_error is None, (
        "an interrupt was recorded as a port-open failure")
    assert port.written == [ECHO_OFF]


def test_open_releases_the_port_on_an_interrupt_in_the_settle(monkeypatch):
    """The settle sleep comes BEFORE any write. An interrupt there leaves an
    open handle and nothing written."""
    exc = KeyboardInterrupt()
    real_sleep = comm_mod.time.sleep

    def _sleep(s):
        monkeypatch.setattr(comm_mod.time, "sleep", real_sleep)
        raise exc
    port = _Port()
    iface = _iface(monkeypatch, port)
    monkeypatch.setattr(comm_mod.time, "sleep", _sleep)
    with pytest.raises(KeyboardInterrupt) as info:
        iface.open()
    assert info.value is exc
    assert port.closed == 1
    assert port.written == []


def test_connect_releases_once_on_an_interrupt_inside_open(monkeypatch):
    """open() releases, then _connect's guard finds nothing left to release.
    The port is closed exactly once, not twice."""
    exc = KeyboardInterrupt()
    port = _RaisingPort(b"SYSTem:ECHO -1", exc)
    with pytest.raises(KeyboardInterrupt) as info:
        _connect(monkeypatch, port)
    assert info.value is exc
    assert port.closed == 1


# ===================================================================== 4
# release() itself
# =====================================================================

def test_release_writes_nothing_and_is_idempotent(monkeypatch):
    port = _Port()
    iface = _iface(monkeypatch, port)
    assert iface.open() is True
    before = list(port.written)
    iface.release()
    iface.release()
    assert port.written == before, "release() wrote to the device"
    assert iface.is_open() is False
    assert port.closed == 1, "a second release() closed the port again"


def test_release_swallows_a_failing_close(monkeypatch):
    """The caller is already propagating the exception that matters."""
    port = _Port()
    iface = _iface(monkeypatch, port)
    assert iface.open() is True

    def _bad_close():
        raise OSError("gone")
    port.close = _bad_close
    iface.release()                      # must not raise


def test_release_with_no_port_is_a_no_op():
    iface = comm_mod.SerialInterface("FAKEPORT")
    iface.release()
