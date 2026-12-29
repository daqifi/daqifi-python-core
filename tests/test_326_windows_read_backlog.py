"""#326: on Windows the bulk readers make one large read, never
``read(in_waiting)``, and python-core's serial ports are opened with a short
read timeout instead of having it changed per read.

Windows is simulated: the serial_read module is given a ``sys`` whose
platform is win32, and the fake ports' classes claim the ``serial`` package,
as pyserial's own do. Every read a fake port serves is recorded with the
function that called ``read``, so a site that went back to calling
``port.read`` itself shows up by name."""

import importlib.util
import io
import os
import sys
import time
import types

import pytest
import serial

from daqifi._internal import serial_read
from daqifi._internal.comm import SerialInterface
from daqifi._internal.serial_read import (
    WIN_PORT_READ_TIMEOUT_S, WIN_READ_SIZE, port_read_timeout, read_backlog,
    uses_blocking_read)
from daqifi.device import NyquistDevice
from daqifi.sdcard import END_OF_FILE_MARKER

_HERE = os.path.dirname(__file__)


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, os.path.join(_HERE, *path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_sd = _load("sd_fakes_326", ("portomatic-generated", "test_sd_card_operations_impl.py"))
_st = _load("stream_fakes_326", ("test_stream_manager_startup_data.py",))


@pytest.fixture
def windows(monkeypatch):
    monkeypatch.setattr(serial_read, "sys", types.SimpleNamespace(platform="win32"))


@pytest.fixture
def posix(monkeypatch):
    monkeypatch.setattr(serial_read, "sys", types.SimpleNamespace(platform="linux"))


class _Recording:
    """Mixin: record (size, bytes waiting, caller, caller's caller) per read,
    and refuse any change of ``timeout`` after construction."""

    def _init_recording(self, timeout=WIN_PORT_READ_TIMEOUT_S):
        self.__dict__["_timeout"] = timeout
        self.reads = []

    @property
    def timeout(self):
        return self._timeout

    @timeout.setter
    def timeout(self, value):
        raise AssertionError("the port's timeout was changed to %r" % (value,))

    def _record(self, n, waiting):
        f1 = sys._getframe(2)
        self.reads.append((n, waiting, f1.f_code.co_name, f1.f_back.f_code.co_name))

    def site_reads(self, site):
        """Reads made on behalf of ``site``: directly, or via read_backlog."""
        return [r for r in self.reads
                if r[2] == site or (r[2] == "read_backlog" and r[3] == site)]


class _Port(_Recording):
    __module__ = "serial.serialwin32"

    def __init__(self, data=b"", timeout=WIN_PORT_READ_TIMEOUT_S):
        self._init_recording(timeout)
        self.data = bytearray(data)

    @property
    def in_waiting(self):
        return len(self.data)

    def read(self, n=1):
        self._record(n, len(self.data))
        out = bytes(self.data[:n])
        del self.data[:n]
        return out


# ---------------------------------------------------------------- the helper

def test_only_a_pyserial_port_with_a_positive_timeout_on_windows_blocks():
    class Other:
        __module__ = "mylib.ports"
        timeout = 0.05

    assert uses_blocking_read(_Port(), windows=True)
    assert not uses_blocking_read(_Port(), windows=False)
    assert not uses_blocking_read(Other(), windows=True)
    for t in (0, None, True, -1, 0.2):   # 0.2: above WIN_PORT_READ_TIMEOUT_S
        assert not uses_blocking_read(_Port(timeout=t), windows=True), t


def test_on_windows_one_large_read_and_no_in_waiting():
    class NoInWaiting(_Port):
        __module__ = "serial.serialwin32"   # a subclass gets its own module

        @property
        def in_waiting(self):
            raise AssertionError("in_waiting read on the Windows path")

    port = NoInWaiting(b"x" * 1000)
    assert read_backlog(port, cap=16 * 1024, windows=True) == b"x" * 1000
    assert [r[0] for r in port.reads] == [WIN_READ_SIZE]


def test_elsewhere_what_is_waiting_capped_and_no_read_when_empty():
    port = _Port(b"y" * 3000)
    assert read_backlog(port, cap=1024, windows=False) == b"y" * 1024
    assert read_backlog(port, windows=False) == b"y" * 1976   # no cap: all
    assert read_backlog(port, windows=False) == b""
    assert [r[0] for r in port.reads] == [1024, 1976]


def test_the_open_time_timeout_is_short_on_windows_only():
    assert port_read_timeout(1.0, windows=True) == WIN_PORT_READ_TIMEOUT_S
    assert port_read_timeout(1.0, windows=False) == 1.0
    assert port_read_timeout(None, windows=False) is None


# ------------------------------------------------- site 2: legacy SD receive

def _legacy_sd(port):
    dev = object.__new__(NyquistDevice)
    dev._comm = types.SimpleNamespace(_serial=port)
    return dev._read_sd_response(0.3, True, echo=b"")


_FILE = b"DAQIFI> " + bytes(range(256)) * 300 + END_OF_FILE_MARKER + b"\r\n"


def test_legacy_sd_receive_reads_large_on_windows(windows):
    port = _Port(_FILE)
    got = _legacy_sd(port)
    assert got.endswith(END_OF_FILE_MARKER + b"\r\n") and len(got) == len(_FILE)
    reads = port.site_reads("_read_sd_response")
    assert reads and {r[0] for r in reads} == {WIN_READ_SIZE}
    assert all(r[2] == "read_backlog" for r in reads)


def test_legacy_sd_receive_reads_what_is_waiting_elsewhere(posix):
    port = _Port(_FILE)
    assert len(_legacy_sd(port)) == len(_FILE)
    assert [r[0] for r in port.site_reads("_read_sd_response")] == [len(_FILE)]


# --------------------------------------------- site 1: newer SD download

class _WinScripted(_Recording, _sd._ScriptedSerialStream):
    __module__ = "serial.serialwin32"

    def __init__(self, *a, **k):
        _sd._ScriptedSerialStream.__init__(self, *a, **k)
        self._init_recording()

    def read(self, n):
        self._record(n, len(self._buf))
        return _sd._ScriptedSerialStream.read(self, n)


def test_newer_sd_download_reads_large_on_windows(windows):
    content = bytes(range(256)) * 200
    transport = _sd._ScriptedTransport()
    win = _WinScripted(
        {b"SD:GET": b"DAQIFI> " + content + END_OF_FILE_MARKER + b"\r\nDAQIFI> "})
    transport.stream = win                       # before connect: the device
    device = _sd._UsbLikeStreamingDevice(name="sd-326", transport=transport)
    device.connect()                             # takes its stream from here
    try:
        sink = io.BytesIO()
        result = device.download_sd_card_file("log.bin", sink,
                                              expected_size=len(content))
        assert sink.getvalue() == content and result.size_verified
        reads = win.site_reads("_receive_sd_file")      # the download's reader
        assert reads and {r[0] for r in reads} == {WIN_READ_SIZE}
        assert all(r[2] == "read_backlog" for r in reads)
    finally:
        device.disconnect()                      # no consumer outlives the test
    settled = len(win.reads)
    time.sleep(0.2)
    assert len(win.reads) == settled             # nothing reads the port now


# --------------------------------------------- site 3: legacy stream readers

class _WinFakeSerial(_Recording, _st._FakeSerial):
    __module__ = "serial.serialwin32"

    def __init__(self, *a, **k):
        _st._FakeSerial.__init__(self, *a, **k)
        self._init_recording()

    def read(self, n):
        self._record(n, len(self.rx))
        return _st._FakeSerial.read(self, n)


_CSV_HEAD = b"# Timestamp Tick Rate: 1000 Hz\nain0_ts,ain0_val\n"
#: Later than _send_start's read window (its 0.2 s settle plus the comm
#: timeout), so the stream bytes reach the reader, not START's own read.
_AFTER_START_S = 1.0
_JSON = (b'{"meta":{"tick_hz":1000}}\n'
         b'{"ts":1000,"ai":[{"ch":0,"val":2048}]}\n'
         b'{"ts":1100,"ai":[{"ch":0,"val":2049}]}\n')


@pytest.mark.parametrize("fmt, data, site", [
    (1, _JSON, "_read_port"),
    (2, _CSV_HEAD + b"1000,2048\n1100,2049\n", "_read_port"),
    (0, _st._frame(msg_time_stamp=1000, analog_in_data=[2048])
        + _st._frame(msg_time_stamp=1100, analog_in_data=[2049]),
     "_read_port"),
], ids=["json", "csv", "protobuf"])
def test_legacy_stream_reads_large_on_windows(windows, fmt, data, site):
    # Delivered after START's own read window (start_delay_s), so the
    # reader under test reads them; bytes that arrive with START are taken
    # by _send_start and the reader then has no read to make.
    fake = _WinFakeSerial(on_start=data, start_delay_s=_AFTER_START_S)
    sm = _st._manager(fake, channels=[0], sample_rate=10, format=fmt)
    sm.start()
    try:
        samples = sm.read(num_samples=2, timeout=5.0)
    finally:
        sm.stop()
    assert len(samples) == 2
    reads = fake.site_reads(site)
    assert reads and {r[0] for r in reads} == {WIN_READ_SIZE}
    assert all(r[2] == "read_backlog" for r in reads)


@pytest.mark.parametrize("fmt, data, site", [
    (1, b'{"meta":{"tick_hz":1000}}\n' + b"".join(
        b'{"ts":%d,"ai":[{"ch":0,"val":2048}]}\n' % (1000 + 100 * i)
        for i in range(20)), "_read_port"),
    (2, _CSV_HEAD + b"".join(b"%d,2048\n" % (1000 + 100 * i) for i in range(20)),
     "_read_port"),
    # A guard, not a must-fail: the protobuf reader already decoded every
    # buffered frame at once and read only with its queue empty.
    (0, b"".join(_st._frame(msg_time_stamp=1000 + 100 * i, analog_in_data=[2048])
                 for i in range(20)), "_read_port"),
], ids=["json", "csv", "protobuf"])
def test_legacy_stream_parses_buffered_records_without_a_read_each(
        windows, fmt, data, site):
    """pc#328 audit r1: on Windows each read_backlog waits up to the port's
    read timeout. A reader that reads before parsing each record is paced at
    one record per timeout (about 20/s at 50 ms), however many records are
    already buffered. With 20 records delivered at once, one read must bring
    them all and the rest must be parsed from the buffer, so at most one more
    read follows the one that brought them (the old reader made ~19)."""
    fake = _WinFakeSerial(on_start=data, start_delay_s=_AFTER_START_S)
    sm = _st._manager(fake, channels=[0], sample_rate=10, format=fmt)
    sm.start()
    try:
        samples = sm.read(num_samples=20, timeout=5.0)
    finally:
        sm.stop()
    assert len(samples) == 20
    reads = fake.site_reads(site)
    # Before the records arrive the reader polls (empty reads); what matters
    # is what it does once they are buffered. r[1] = bytes waiting.
    first = next(i for i, r in enumerate(reads) if r[1])
    after = reads[first + 1:]
    assert len(after) <= 1, after   # one read per record would be ~19



@pytest.mark.parametrize("fmt, data", [
    (1, _JSON), (2, _CSV_HEAD + b"1000,2048\n1100,2049\n"),
    (0, _st._frame(msg_time_stamp=1000, analog_in_data=[2048])
        + _st._frame(msg_time_stamp=1100, analog_in_data=[2049])),
], ids=["json", "csv", "protobuf"])
def test_callback_stream_reads_as_before_on_windows(windows, fmt, data):
    """Callback mode keeps the old read, read(in_waiting): stop() ends the
    worker between records, so it would drop the rest of a large read.
    Delivering that is a later change (#326 part B)."""
    fake = _WinFakeSerial(on_start=data, start_delay_s=_AFTER_START_S)
    sm = _st._manager(fake, channels=[0], sample_rate=10, format=fmt)
    got = []
    sm.start(callback=got.append)
    try:
        deadline = time.monotonic() + 5.0
        while len(got) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
    finally:
        sm.stop()
    assert len(got) == 2
    reads = fake.site_reads("_read_port")
    assert reads and all(r[2] == "_read_port" for r in reads)   # no read_backlog
    assert all(r[0] == r[1] for r in reads)                    # n == in_waiting


class _WinBlockingSerial(_WinFakeSerial):
    """A Windows read waits the whole port timeout when fewer bytes than
    asked for are there (pyserial's serialwin32 read), then returns them."""
    __module__ = "serial.serialwin32"   # not inherited: uses_blocking_read checks it

    def read(self, n):              # same frame depth as _WinFakeSerial's
        time.sleep(WIN_PORT_READ_TIMEOUT_S)
        self._record(n, len(self.rx))
        return _st._FakeSerial.read(self, n)


_TWO = {
    1: _JSON,
    2: _CSV_HEAD + b"1000,2048\n1100,2049\n",
    0: _st._frame(msg_time_stamp=1000, analog_in_data=[2048])
       + _st._frame(msg_time_stamp=1100, analog_in_data=[2049]),
}


@pytest.mark.parametrize("fmt", [1, 2, 0], ids=["json", "csv", "protobuf"])
@pytest.mark.parametrize("call", ["read", "read_all"])
def test_a_read_that_crosses_the_deadline_loses_no_buffered_record(
        windows, fmt, call):
    """pc#328 audit r7 #0: both records come in one 50 ms read that ends past
    a 15 ms deadline. The second is already buffered, so read(2) returns it
    and read_all() includes it, instead of leaving it for start() to drop."""
    fake = _WinBlockingSerial(on_start=_TWO[fmt], start_delay_s=_AFTER_START_S)
    sm = _st._manager(fake, channels=[0], sample_rate=10, format=fmt)
    sm.start()
    try:
        time.sleep(_AFTER_START_S + 0.3)        # both records are waiting
        before = len(fake.site_reads("_read_port"))
        if call == "read":
            got = sm.read(num_samples=2, timeout=0.015)
        else:
            got = list(sm.read_all(duration=0.015))
        reads = fake.site_reads("_read_port")[before:]
    finally:
        sm.stop()
    assert [x.channels[0] for x in got] == [2048, 2049], got
    assert len(reads) == 1, reads               # no second port read for them


def test_protobuf_frames_from_start_are_parsed_before_a_port_read(windows):
    """pc#328 audit r7 #1: frames that came with START's reply sit in the
    buffer; read() parses them first and makes no 50 ms port read."""
    fake = _WinBlockingSerial(on_start=_TWO[0])     # arrives with START
    sm = _st._manager(fake, channels=[0], sample_rate=10, format=0)
    sm.start()
    try:
        assert sm._pb_buffer, "the test needs START's reply buffered"
        before = len(fake.site_reads("_read_port"))
        got = sm.read(num_samples=2, timeout=5.0)
        reads = fake.site_reads("_read_port")[before:]
    finally:
        sm.stop()
    assert len(got) == 2
    assert reads == [], reads


class _Clock:
    """devices.py's clock: a read on the Windows path takes 50 ms."""

    def __init__(self):
        self.t = 1000.0

    def monotonic(self):
        return self.t

    def sleep(self, dt):
        self.t += dt

    def time(self):
        return self.t


def test_sd_download_measures_quiet_after_the_read(windows, monkeypatch):
    """pc#328 audit r7 #4: the 250 ms of quiet that ends a sized download is
    measured after each empty read (which takes 50 ms on Windows), so a
    download whose quiet completes just inside the total cap returns."""
    import daqifi.devices as devices_mod
    content = b"z" * 512
    transport = _sd._ScriptedTransport()
    win = _WinScripted(
        {b"SD:GET": b"DAQIFI> " + content + END_OF_FILE_MARKER + b"\r\nDAQIFI> "})
    transport.stream = win
    device = _sd._UsbLikeStreamingDevice(name="sd-326-q", transport=transport)
    device.connect()
    clock = _Clock()
    real_read = win.read

    def timed_read(n):
        clock.t += WIN_PORT_READ_TIMEOUT_S
        return real_read(n)

    try:
        monkeypatch.setattr(win, "read", timed_read)
        monkeypatch.setattr(devices_mod, "time", clock)
        # Quiet completes after the read at +0.34 s (pre-read +0.29 s); a
        # pre-read clock would see it only at +0.35 s, past this cap.
        device._SD_DOWNLOAD_TIMEOUT_S = 0.32
        sink = io.BytesIO()
        result = device.download_sd_card_file("log.bin", sink,
                                              expected_size=len(content))
    finally:
        monkeypatch.undo()
        device.disconnect()
    assert sink.getvalue() == content and result.size_verified


# ------------------------------------------------------- the open-time timeout

def test_legacy_port_opens_with_the_short_read_timeout_on_windows(windows, monkeypatch):
    seen = {}

    def fake_serial(**kwargs):
        seen.update(kwargs)
        raise serial.SerialException("stop after capturing the open arguments")

    monkeypatch.setattr(serial, "Serial", fake_serial)
    comm = SerialInterface("TEST-NOT-A-PORT", timeout=1.0)
    assert comm.open() is False
    assert seen["timeout"] == WIN_PORT_READ_TIMEOUT_S
    assert seen["write_timeout"] == 1.0          # unchanged: still self.timeout
    assert comm.timeout == 1.0                   # send_command's window too


def test_legacy_port_keeps_its_timeout_elsewhere(posix, monkeypatch):
    seen = {}

    def fake_serial(**kwargs):
        seen.update(kwargs)
        raise serial.SerialException("stop")

    monkeypatch.setattr(serial, "Serial", fake_serial)
    assert SerialInterface("TEST-NOT-A-PORT", timeout=1.0).open() is False
    assert seen["timeout"] == 1.0


class _OpenedPort:
    """What the newer transport gets back from serial.Serial: records every
    timeout it is given (the transport sets it once, right after open)."""

    def __init__(self, **kwargs):
        self.kwargs = kwargs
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
    ("win32", WIN_PORT_READ_TIMEOUT_S), ("linux", 0.5)])
def test_newer_transport_sets_the_read_timeout_once_at_open(monkeypatch, platform, expected):
    from daqifi.transport import SerialStreamTransport

    monkeypatch.setattr(serial_read, "sys", types.SimpleNamespace(platform=platform))
    opened = []
    monkeypatch.setattr(serial, "Serial", lambda **k: opened.append(_OpenedPort(**k)) or opened[-1])
    transport = SerialStreamTransport("TEST-NOT-A-PORT")
    try:
        transport.connect()
        assert len(opened) == 1
        port = opened[0]
        assert port.timeout == expected
        assert len(port.timeouts) == 2      # the open value, then this one
    finally:
        transport.close()
