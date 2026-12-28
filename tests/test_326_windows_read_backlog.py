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
import threading
import time
import types

import pytest
import serial

from daqifi import streaming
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
    for t in (0, None, True, -1):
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
    sink = io.BytesIO()
    result = device.download_sd_card_file("log.bin", sink, expected_size=len(content))
    assert sink.getvalue() == content and result.size_verified
    reads = win.site_reads("_receive_sd_file")      # the download's reader
    assert reads and {r[0] for r in reads} == {WIN_READ_SIZE}
    assert all(r[2] == "read_backlog" for r in reads)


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
    (1, _JSON, "_port_bytes"),
    (2, _CSV_HEAD + b"1000,2048\n1100,2049\n", "_port_bytes"),
    (0, _st._frame(msg_time_stamp=1000, analog_in_data=[2048])
        + _st._frame(msg_time_stamp=1100, analog_in_data=[2049]),
     "_port_bytes"),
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


@pytest.mark.parametrize("fmt, data", [
    (1, _JSON),
    (2, _CSV_HEAD + b"1000,2048\n1100,2049\n"),
    (0, _st._frame(msg_time_stamp=1000, analog_in_data=[2048])
        + _st._frame(msg_time_stamp=1100, analog_in_data=[2049])),
], ids=["json", "csv", "protobuf"])
def test_start_reads_the_first_stream_bytes_large_on_windows(windows, fmt, data):
    """pc#328 r4: the bytes that arrive with START are the stream's first
    (on a busy stream START's read window takes a whole second of them), so
    _send_start reads them with read_backlog too: one large read each, never
    read(in_waiting). They still reach the parser."""
    fake = _WinFakeSerial(on_start=data)
    sm = _st._manager(fake, channels=[0], sample_rate=10, format=fmt)
    sm.start()
    try:
        samples = sm.read(num_samples=2, timeout=5.0)
    finally:
        sm.stop()
    assert len(samples) == 2
    reads = fake.site_reads("_send_start")
    assert reads and all(r[2] == "read_backlog" and r[0] == WIN_READ_SIZE
                         for r in reads), reads


@pytest.mark.parametrize("fmt, data, site", [
    (1, b'{"meta":{"tick_hz":1000}}\n' + b"".join(
        b'{"ts":%d,"ai":[{"ch":0,"val":2048}]}\n' % (1000 + 100 * i)
        for i in range(20)), "_port_bytes"),
    (2, _CSV_HEAD + b"".join(b"%d,2048\n" % (1000 + 100 * i) for i in range(20)),
     "_port_bytes"),
    # A guard, not a must-fail: the protobuf reader already decoded every
    # buffered frame at once and read only with its queue empty.
    (0, b"".join(_st._frame(msg_time_stamp=1000 + 100 * i, analog_in_data=[2048])
                 for i in range(20)), "_port_bytes"),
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


# ------------------------------------------- pc#328: stop() keeps what was read

_N = 60
_SITES = {1: "_port_bytes", 2: "_port_bytes", 0: "_port_bytes"}
_FMTS = pytest.mark.parametrize("fmt", [1, 2, 0], ids=["json", "csv", "protobuf"])


def _records(fmt, n=_N, first_ts=1000):
    """``n`` one-channel records in format ``fmt``, as one burst."""
    if fmt == 1:
        return b'{"meta":{"tick_hz":1000}}\n' + b"".join(
            b'{"ts":%d,"ai":[{"ch":0,"val":2048}]}\n' % (first_ts + i)
            for i in range(n))
    if fmt == 2:
        return _CSV_HEAD + b"".join(
            b"%d,2048\n" % (first_ts + i) for i in range(n))
    return b"".join(_st._frame(msg_time_stamp=first_ts + i, analog_in_data=[2048])
                    for i in range(n))


def _until(cond, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not cond() and time.monotonic() < deadline:
        time.sleep(0.005)
    return cond()


def _drop_logs(caplog):
    return [r.getMessage() for r in caplog.records
            if "then discarded" in r.getMessage()]


@_FMTS
def test_stop_delivers_the_records_already_read(windows, fmt, caplog):
    """pc#328: one Windows read brings a whole burst in; the worker delivers
    it one record at a time. A stop() from another thread while the first
    record is in the callback must still deliver the other _N - 1, from the
    buffer, without another read. (At d7edd178 only the first arrived.)"""
    fake = _WinFakeSerial(on_start=_records(fmt), start_delay_s=_AFTER_START_S)
    sm = _st._manager(fake, channels=[0], sample_rate=10, format=fmt)
    seen, where, first = [], {}, threading.Event()

    def cb(sample):
        seen.append(sample)
        if len(seen) == 1:
            where.update(pending=len(sm._pending_pb_samples),
                         text=len(sm._read_buffer), pb=len(sm._pb_buffer))
            first.set()
            assert _until(sm._stop_event.is_set)   # hold it until stop()

    sm.start(callback=cb)
    assert first.wait(5.0)
    sm.stop()
    assert len(seen) == _N
    assert [s.timestamp for s in seen] == sorted(s.timestamp for s in seen)
    assert not fake.site_reads(_SITES[fmt])   # the parser never reads the port
    assert sm._thread is None and not _drop_logs(caplog)
    # Where the rest sat when stop() was asked for: protobuf decodes a
    # read's frames at once into the sample queue; text stays as text.
    if fmt == 0:
        assert where == dict(pending=_N - 1, text=0, pb=0)
    else:
        assert where["pending"] == 0 and where["text"] > 0 and where["pb"] == 0


@_FMTS
def test_a_stop_from_the_callback_delivers_nothing_more(windows, fmt, caplog):
    """A callback that stops after a sample gets no more, as before pc#328.
    What was already buffered is discarded, and since r5 counted and logged
    once like any discard at stop() (it used to vanish silently)."""
    fake = _WinFakeSerial(on_start=_records(fmt), start_delay_s=_AFTER_START_S)
    sm = _st._manager(fake, channels=[0], sample_rate=10, format=fmt)
    seen, done = [], threading.Event()

    def cb(sample):
        seen.append(sample)
        if len(seen) == 1:
            sm.stop()
            done.set()

    sm.start(callback=cb)
    assert done.wait(5.0)
    worker = sm._thread
    if worker is not None:
        worker.join(5.0)
        assert not worker.is_alive()
    time.sleep(0.1)
    assert len(seen) == 1
    assert sm.stop_discarded_records == _N - 1
    # protobuf decodes a whole read at once: the rest waits as samples
    assert (sm.stop_discarded_bytes == 0) if fmt == 0 else (sm.stop_discarded_bytes > 0)
    logs = _drop_logs(caplog)
    assert len(logs) == 1 and "the callback called stop()" in logs[0], logs
    assert not sm._reader.is_alive()      # the reader ended with it


def test_a_slow_callback_cannot_hold_stop_and_the_drop_is_logged(
        windows, caplog):
    """The drain is bounded by drain_timeout: with a callback slower than
    it allows, stop() returns after about drain_timeout; no callback starts
    after it returns; and what was left is counted exactly and logged."""
    fake = _WinFakeSerial(on_start=_records(1), start_delay_s=_AFTER_START_S)
    sm = _st._manager(fake, channels=[0], sample_rate=10, format=1)
    seen, first = [], threading.Event()

    def cb(sample):
        seen.append(sample)
        if len(seen) == 1:
            first.set()
            assert _until(sm._stop_event.is_set)
        else:
            time.sleep(0.05)

    sm.start(callback=cb)
    assert first.wait(5.0)
    t0 = time.monotonic()
    sm.stop(drain_timeout=0.3)
    took = time.monotonic() - t0
    at_return = len(seen)
    time.sleep(0.4)
    assert len(seen) == at_return, "a callback started after stop() returned"
    assert took < 1.0, took
    assert 2 <= at_return < _N
    assert sm._thread is None
    logs = _drop_logs(caplog)
    assert len(logs) == 1 and "drain_timeout (0.3 s) ran out" in logs[0], logs
    assert "%d buffered samples" % (at_return - 1) in logs[0], logs
    # Exact: every record was either delivered or counted as discarded.
    assert at_return + sm.stop_discarded_records == _N
    assert ("discarded %d samples" % sm.stop_discarded_records) in logs[0]


def test_no_callback_after_the_callback_raised(windows):
    fake = _WinFakeSerial(on_start=_records(1), start_delay_s=_AFTER_START_S)
    sm = _st._manager(fake, channels=[0], sample_rate=10, format=1)
    seen, first = [], threading.Event()

    def cb(sample):
        seen.append(sample)
        first.set()
        raise RuntimeError("callback failed")

    sm.start(callback=cb)
    assert first.wait(5.0)
    assert _until(lambda: sm._thread is None or not sm._thread.is_alive())
    sm.stop()
    time.sleep(0.1)
    assert len(seen) == 1


@_FMTS
def test_the_drain_parses_what_is_buffered_and_never_reads(windows, fmt):
    """Each buffer the drain empties, directly: whole text records in
    _read_buffer, whole protobuf frames in _pb_buffer (not yet decoded).
    More bytes wait at the port; the drain must not read them."""
    fake = _WinFakeSerial()
    fake.rx += _records(fmt, first_ts=5000)
    sm = _st._manager(fake, channels=[0], sample_rate=10, format=fmt)
    if fmt == 0:
        sm._pb_buffer.extend(_records(0))
    else:
        sm._read_buffer = _records(fmt).decode()
    seen = []
    sm._callback = seen.append
    session = streaming._SessionStop()
    session.deadline = time.monotonic() + 5.0     # STOP answered
    session.set()
    sm._drain_after_stop(session)
    assert len(seen) == _N
    assert not fake.site_reads(_SITES[fmt])
    assert sm._drain_only is False


# ------------------------------------- pc#328 r3: the port reader (design B)

def _json_rec(ts, val=2048):
    return b'{"ts":%d,"ai":[{"ch":0,"val":%d}]}\n' % (ts, val)


class _QueuedWinPort(_WinFakeSerial):
    """A Windows port whose driver queue holds QUEUE bytes, fed by the
    "device" at ``rate`` bytes/s from START until ``total`` bytes were sent
    or STOP arrives. What does not fit is counted in ``overflow`` (the
    board would drop it). Every read records (thread name, STOP seen)."""

    __module__ = "serial.serialwin32"   # a subclass gets its own module
    QUEUE = 16 * 1024

    def __init__(self, total_records, rate=400_000, **kw):
        super().__init__(**kw)
        self.overflow = 0
        self.sent = 0
        self.stopped = threading.Event()
        self.read_log = []
        self._recs = [_json_rec(1000 + i) for i in range(total_records)]
        self._rate = rate

    def write(self, data):
        command = data.decode().strip()
        if "STREAM:STOP" in command.upper():
            self.stopped.set()
        if "STREAM:START" in command.upper():
            self.writes.append(command)
            with self.lock:
                self.rx += b'{"meta":{"tick_hz":1000}}\n'
            threading.Thread(target=self._feed, daemon=True).start()
            return len(data)
        return super().write(data)

    def _feed(self):
        time.sleep(_AFTER_START_S)
        i = 0
        step = 0.005
        per_step = int(self._rate * step)
        while i < len(self._recs) and not self.stopped.is_set():
            chunk = bytearray()
            while i < len(self._recs) and len(chunk) < per_step:
                chunk += self._recs[i]
                i += 1
            with self.lock:
                room = self.QUEUE - len(self.rx)
                if len(chunk) > room:
                    self.overflow += len(chunk) - max(room, 0)
                    chunk = chunk[:max(room, 0)]
                self.rx += chunk
                self.sent = i
            time.sleep(step)

    def read(self, n):
        self.read_log.append((threading.current_thread().name,
                              self.stopped.is_set()))
        return super().read(n)


@pytest.mark.parametrize("platform", ["windows", "posix"])
def test_the_port_is_read_while_the_callback_works(request, platform):
    """r3, measured on the board: with the worker reading the port only
    between callbacks, one long callback let the driver queue overflow and
    the device dropped samples. Now a separate reader keeps reading: a
    100 ms callback while 40 KB arrive (the queue holds 16 KB) loses
    nothing, and every record is delivered. Both read paths: the Windows
    one large read, and POSIX read(in_waiting)."""
    request.getfixturevalue(platform)
    n = 4000
    fake = _QueuedWinPort(total_records=n)
    sm = _st._manager(fake, channels=[0], sample_rate=10, format=1)
    seen = []

    def cb(sample):
        seen.append(sample)
        if len(seen) == 10:
            time.sleep(0.1)

    sm.start(callback=cb)
    try:
        assert _until(lambda: len(seen) == n, timeout=10.0), len(seen)
    finally:
        sm.stop()
    assert fake.overflow == 0, fake.overflow
    assert len(seen) == n and sm.dropped_bytes == 0


def test_stop_ends_the_reader_before_stop_reads_and_sends_stop_before_the_drain(windows):
    """Exactly one reader of the port: none of the reader thread's reads
    happens after STOP was written (STOP's reply is read by stop() alone).
    And STOP goes out before the drain, so the board does not stream into
    nobody's read while slow callbacks run: the second callback, the first
    drained one, already sees STOP written."""
    fake = _QueuedWinPort(total_records=200, rate=100_000)
    sm = _st._manager(fake, channels=[0], sample_rate=10, format=1)
    seen, first, stop_seen = [], threading.Event(), []

    def cb(sample):
        seen.append(sample)
        if len(seen) == 1:
            first.set()
            assert _until(sm._stop_event.is_set)
        elif len(seen) == 2:
            stop_seen.append(fake.stopped.is_set())

    sm.start(callback=cb)
    assert first.wait(5.0)
    time.sleep(0.3)                 # the reader queues records meanwhile
    sm.stop()
    assert stop_seen == [True], stop_seen
    after_stop = [name for name, stopped in fake.read_log if stopped]
    assert "daqifi-port-reader" not in after_stop, after_stop
    assert not any(t.name == "daqifi-port-reader" and t.is_alive()
                   for t in threading.enumerate())


class _ScriptedReader:
    """Stands in for _PortReader: take() serves (gap, data) items."""

    def __init__(self, items):
        self.items = list(items)
        self.dropped_bytes = 0
        self.queued_bytes = 0

    def take(self, limit=None):
        return self.items.pop(0) if self.items else (False, b"")

    def raise_if_failed(self):
        pass

    def stop(self, timeout):
        pass

    def is_alive(self):
        return False


@pytest.mark.parametrize("fmt, before, after", [
    (1, b'{"meta":{"tick_hz":1000}}\n' + _json_rec(1000, 2048)
        + b'{"ts":1001,"ai":[{"ch":0,"val":20',
     b'49}]}\n' + _json_rec(1002, 2050)),
    (2, _CSV_HEAD + b"1000,2048\n1001,20", b"49\n1002,2050\n"),
], ids=["json", "csv"])
def test_a_host_queue_gap_never_joins_the_halves_of_a_record(fmt, before, after):
    """A drop cut record 1001 in the middle of its value. Joined, the two
    halves read 2049, a plausible wrong value. After the gap mark the
    partial record is discarded and parsing resumes at the next line."""
    fake = _WinFakeSerial()
    sm = _st._manager(fake, channels=[0], sample_rate=10, format=fmt,
                      integer_units="raw")
    sm._reader = _ScriptedReader([(False, before), (True, after)])
    got = []
    for _ in range(20):
        sample = sm._read_sample()
        if sample is not None:
            got.append((round(sample.timestamp * 1000), sample.channels[0]))
    assert got == [(1000, 2048.0), (1002, 2050.0)], got


def test_a_host_queue_gap_ends_a_protobuf_stream():
    """Length-prefixed protobuf frames have no sync mark: after a cut the
    stream ends with an error instead of guessing where a frame starts."""
    fake = _WinFakeSerial()
    sm = _st._manager(fake, channels=[0], sample_rate=10, format=0)
    whole = _st._frame(msg_time_stamp=1000, analog_in_data=[2048])
    cut = _st._frame(msg_time_stamp=1001, analog_in_data=[2049])
    sm._reader = _ScriptedReader([(False, whole + cut[:3]), (True, cut[3:] + whole)])
    first = sm._read_sample()
    assert first is not None and first.channels[0] == 2048
    with pytest.raises(streaming.CommandError, match="resynchronised"):
        for _ in range(5):
            sm._read_sample()


def test_the_host_queue_is_capped_and_a_drop_is_logged_once_per_episode(caplog):
    reader = streaming._PortReader(port=None, cap=100)
    reader._put(b"a" * 60)
    reader._put(b"b" * 60)          # does not fit: dropped, gap marked
    reader._put(b"c" * 60)          # still full: same gap, same episode
    assert reader.dropped_bytes == 120 and reader.queued_bytes == 60
    starts = [r for r in caplog.records if "queue full" in r.getMessage()]
    assert len(starts) == 1
    assert reader.take() == (False, b"a" * 60)     # below half: episode ends
    ends = [r.getMessage() for r in caplog.records if "room again" in r.getMessage()]
    assert len(ends) == 1 and "120 bytes" in ends[0], ends
    reader._put(b"d" * 10)
    gap, data = reader.take()                      # the gap comes first
    assert gap is streaming._GAP and data == b"d" * 10   # b"c" * 60 ended mid-record


def test_a_read_error_ends_the_stream_and_no_thread_outlives_stop(windows):
    class Failing(_WinFakeSerial):
        __module__ = "serial.serialwin32"   # a subclass gets its own module

        def __init__(self, **kw):
            super().__init__(**kw)
            self.fail = threading.Event()

        def read(self, n):
            if self.fail.is_set():
                raise OSError("device unplugged")
            return super().read(n)

    fake = Failing(on_start=_records(1), start_delay_s=_AFTER_START_S)
    sm = _st._manager(fake, channels=[0], sample_rate=10, format=1)
    seen = []
    sm.start(callback=seen.append)
    assert _until(lambda: len(seen) == _N)
    fake.fail.set()
    assert _until(lambda: sm._state == streaming.StreamState.ERROR), sm._state
    assert _until(lambda: not sm._thread.is_alive())
    sm.stop()
    assert not sm._reader.is_alive()
    assert not any(t.name == "daqifi-port-reader" and t.is_alive()
                   for t in threading.enumerate())



# ------------------------------- pc#328 r5: stop(drain_timeout) and counting

def _slow_stream(fmt, n, per_callback_s):
    """A stream whose callback is slower than the data: after the first
    record it takes ``per_callback_s`` each, so a backlog builds at once."""
    fake = _WinFakeSerial(on_start=_records(fmt, n=n), start_delay_s=_AFTER_START_S)
    sm = _st._manager(fake, channels=[0], sample_rate=10, format=fmt)
    seen, first = [], threading.Event()

    def cb(sample):
        seen.append(sample)
        if len(seen) == 1:
            first.set()
            assert _until(sm._stop_event.is_set)
        else:
            time.sleep(per_callback_s)

    sm.start(callback=cb)
    assert first.wait(5.0)
    return sm, seen


def test_the_default_drain_delivers_a_backlog_longer_than_the_old_join(windows, caplog):
    """r4 on the board: up to 2.4 s of samples had reached the PC and were
    dropped at stop(). By default (5 s) a 2.5 s backlog is delivered whole,
    and the join is not the old 2 s that would cut it short."""
    n = 250
    sm, seen = _slow_stream(1, n, 0.01)
    t0 = time.monotonic()
    sm.stop()
    took = time.monotonic() - t0
    assert len(seen) == n, (len(seen), took)
    assert 2.2 < took < 5.0, took
    # only the last record's line end was left (every buffered byte counts)
    assert sm.stop_discarded_bytes == 1 and sm.stop_discarded_records == 0
    assert not _drop_logs(caplog)


def test_drain_timeout_0_delivers_nothing_more_and_counts_it(windows, caplog):
    sm, seen = _slow_stream(2, _N, 0.01)
    t0 = time.monotonic()
    sm.stop(drain_timeout=0)
    took = time.monotonic() - t0
    time.sleep(0.2)
    assert len(seen) == 1 and took < 1.0, (len(seen), took)
    assert sm.stop_discarded_records == _N - 1
    # exactly records 1001..1059 with their line ends
    assert sm.stop_discarded_bytes == len("".join(
        "%d,2048\n" % (1000 + i) for i in range(1, _N)))
    logs = _drop_logs(caplog)
    assert len(logs) == 1 and "drain_timeout was 0" in logs[0], logs


@pytest.mark.parametrize("bad", [-1, -0.001, float("nan"), float("inf"), "1", True, object()])
def test_drain_timeout_must_be_a_finite_non_negative_number(bad):
    fake = _WinFakeSerial()
    sm = _st._manager(fake, channels=[0], sample_rate=10, format=1)
    with pytest.raises(ValueError, match="drain_timeout"):
        sm.stop(drain_timeout=bad)
    assert not any("STOP" in w.upper() for w in fake.writes)   # refused first


@pytest.mark.parametrize("big", [1e10, threading.TIMEOUT_MAX])
def test_a_drain_timeout_too_long_to_wait_is_refused_before_stop(windows, big):
    """pc#328 r4: the wait for the worker is drain_timeout plus
    _STOP_JOIN_TIMEOUT_S, and a wait above threading.TIMEOUT_MAX raises
    OverflowError. Such a drain_timeout is refused before STOP is sent or
    the session touched: the stream goes on, and a later stop() ends it."""
    fake = _WinFakeSerial(on_start=_records(2), start_delay_s=_AFTER_START_S)
    sm = _st._manager(fake, channels=[0], sample_rate=10, format=2)
    first = threading.Event()
    sm.start(callback=lambda s: first.set())
    assert first.wait(5.0)
    sent = len(fake.writes)
    with pytest.raises(ValueError, match="drain_timeout must be at most"):
        sm.stop(drain_timeout=big)
    assert len(fake.writes) == sent and not sm._stop_event.is_set()
    assert sm._state == streaming.StreamState.RUNNING
    sm.stop(drain_timeout=threading.TIMEOUT_MAX - streaming._STOP_JOIN_TIMEOUT_S)
    assert sm._state == streaming.StreamState.STOPPED and sm._thread is None


def test_an_interrupt_during_stop_still_ends_the_worker(windows, monkeypatch):
    """pc#328 r4: stop() ends the port reader before STOP goes out, so an
    interrupt during STOP's round trip must still signal the worker, or it
    would poll an unread port forever. A second stop() then sends STOP."""
    fake = _WinFakeSerial(on_start=_records(2), start_delay_s=_AFTER_START_S)
    sm = _st._manager(fake, channels=[0], sample_rate=10, format=2)
    first = threading.Event()
    sm.start(callback=lambda s: first.set())
    assert first.wait(5.0)
    worker = sm._thread
    real = sm._comm.send_command
    calls = []

    def interrupted(cmd, *a, **k):
        calls.append(cmd)
        if len(calls) == 1:
            raise KeyboardInterrupt
        return real(cmd, *a, **k)

    monkeypatch.setattr(sm._comm, "send_command", interrupted)
    with pytest.raises(KeyboardInterrupt):
        sm.stop()
    assert sm._stop_event.is_set()
    assert _until(lambda: not worker.is_alive())
    sm.stop()
    assert len(calls) == 2 and sm._state == streaming.StreamState.STOPPED


def test_the_record_count_is_unknown_when_counting_takes_too_long(windows, monkeypatch, caplog):
    monkeypatch.setattr(streaming, "_DISCARD_COUNT_BUDGET_S", 0.0)
    sm, seen = _slow_stream(1, _N, 0.01)
    sm.stop(drain_timeout=0)
    assert sm.stop_discarded_records is None and sm.stop_discarded_bytes > 0
    logs = _drop_logs(caplog)
    assert len(logs) == 1 and "an unknown number of samples" in logs[0], logs


def test_a_partial_record_alone_is_counted_but_not_warned(caplog):
    fake = _WinFakeSerial()
    sm = _st._manager(fake, channels=[0], sample_rate=10, format=1)
    sm._read_buffer = '{"ts":1001,"ai":[{"ch":0,"val":20'
    session = streaming._SessionStop()
    session.deadline = time.monotonic() + 5.0     # STOP answered
    session.set()
    sm._drain_after_stop(session)
    assert sm.stop_discarded_bytes == len('{"ts":1001,"ai":[{"ch":0,"val":20')
    assert sm.stop_discarded_records == 0
    assert sm._read_buffer == "" and not _drop_logs(caplog)


def test_start_resets_the_discard_counters(windows):
    sm, seen = _slow_stream(1, _N, 0.0)
    sm.stop(drain_timeout=0)
    assert sm.stop_discarded_records == _N - 1
    sm.start(callback=lambda s: None)
    assert sm.stop_discarded_bytes == 0 and sm.stop_discarded_records == 0
    assert sm._stop_timing == {}
    sm.stop()


def test_stop_records_when_each_of_its_steps_happened(windows):
    """For the board script (pc#328 r5): when stop() was called, when the
    reader's last read returned, when it was joined, when STOP went out and
    when its reply was read, when the worker was joined -- in that order."""
    sm, seen = _slow_stream(1, _N, 0.0)
    sm.stop()
    t = sm._stop_timing
    order = ["called", "reader_joined", "stop_sent", "stop_replied", "worker_joined"]
    assert all(t.get(k) is not None for k in order), t
    assert [t[k] for k in order] == sorted(t[k] for k in order), t
    assert t["reader_last_read"] is not None and t["reader_last_read"] <= t["reader_joined"]


@pytest.mark.parametrize("raised", [False, True], ids=["normal", "exception"])
def test_the_context_managers_drain_except_when_leaving_on_an_exception(monkeypatch, raised):
    """Internal callers: leaving a with block on an exception (Ctrl-C
    included) must not wait up to 5 s for a backlog; a normal exit keeps the
    default. Same for the async manager, which also passes drain_timeout."""
    import asyncio
    calls = []
    monkeypatch.setattr(streaming.StreamManager, "start", lambda self, callback=None: None)
    monkeypatch.setattr(streaming.StreamManager, "stop",
                        lambda self, drain_timeout=None: calls.append(drain_timeout))
    fake = _WinFakeSerial()
    sm = _st._manager(fake, channels=[0], sample_rate=10, format=1)
    try:
        with sm:
            if raised:
                raise KeyboardInterrupt
    except KeyboardInterrupt:
        pass
    am = streaming.AsyncStreamManager.__new__(streaming.AsyncStreamManager)
    am._stream = sm

    async def run():
        try:
            async with am:
                if raised:
                    raise RuntimeError("boom")
        except RuntimeError:
            pass
        await am.stop(drain_timeout=1.5)

    asyncio.run(run())
    want = 0 if raised else None
    assert calls == [want, want, 1.5], calls


# ------------------------------------- pc#328 r6: the reader's settle window

class _TimedWinPort:
    """A Windows pyserial-like port for the reader alone. A read returns the
    bytes released by then; with none it waits ``block_s`` (the port's read
    timeout) and returns b"". Every read's start time is recorded and
    signalled. ``fail`` makes every read from then on raise."""
    __module__ = "serial.serialwin32"
    timeout = WIN_PORT_READ_TIMEOUT_S

    def __init__(self, block_s=0.005):
        self.block_s = block_s
        self.lock = threading.Lock()
        self.pending = []           # (release perf_counter, bytes)
        self.starts = []
        self.started = threading.Event()
        self.fail = False

    def release(self, at, data):
        with self.lock:
            self.pending.append((at, data))

    def _due(self):
        now = time.perf_counter()
        with self.lock:
            out = b"".join(d for t, d in self.pending if t <= now)
            self.pending = [(t, d) for t, d in self.pending if t > now]
        return out

    def read(self, n):
        self.starts.append(time.perf_counter())
        self.started.set()
        if self.fail:
            raise OSError("the port went away")
        data = self._due()
        if not data:
            time.sleep(self.block_s)
        return data


def _reader(port):
    r = streaming._PortReader(port)
    r.start()
    assert port.started.wait(5.0)
    return r


def _queued(reader):
    out = b""
    while True:
        gap, data = reader.take()
        assert not gap
        if not data:
            return out
        out += bytes(data)


def test_the_reader_reads_what_reached_the_port_just_after_stop(windows):
    """r6: a stop() that lands just after a read no longer leaves in the port
    what reaches the PC a moment later: what arrives 10 ms after the call is
    read within a 30 ms settle (at ee7ed49f the reader ended at once)."""
    port = _TimedWinPort()
    reader = _reader(port)
    burst = b"1000,2048\n" * 50
    called = time.perf_counter()
    port.release(called + 0.010, burst)
    reader.stop(0.5, settle_s=0.030)
    assert not reader.is_alive()
    assert _queued(reader) == burst
    assert port.starts[-1] >= called + 0.030   # the last read started late


def test_without_a_settle_the_reader_ends_at_once(windows):
    """settle_s=0 (drain_timeout=0, the error paths): no read starts after
    the call beyond the one in flight, so a later burst stays unread."""
    port = _TimedWinPort()
    reader = _reader(port)
    called = time.perf_counter()
    port.release(called + 0.010, b"1000,2048\n")
    reader.stop(0.5)
    assert not reader.is_alive()
    assert _queued(reader) == b""
    assert len([t for t in port.starts if t >= called + 0.002]) <= 1


def test_the_settle_counts_from_the_call_by_read_start(windows):
    """The window is measured from the stop() call and judged by when a read
    STARTED: exactly one read starts after call + settle_s. With reads that
    each wait 40 ms, a window counted from when the reader saw the flag
    reads twice past it, and one judged by when a read ENDED reads not at
    all past it."""
    port = _TimedWinPort(block_s=0.040)
    reader = streaming._PortReader(port)
    reader.start()
    assert port.started.wait(5.0)
    port.started.clear()
    assert port.started.wait(5.0)       # a read has just started
    called = time.perf_counter()
    reader.stop(0.5, settle_s=0.020)
    assert not reader.is_alive()
    late = [t for t in port.starts if t >= called + 0.020]
    assert len(late) == 1, [round((t - called) * 1000, 1) for t in port.starts]


def test_a_port_failing_in_the_settle_window_ends_it_at_once(windows):
    """A read error inside the window ends the reader at once (well before
    a 0.5 s window), and the error is kept for the worker and stop()."""
    port = _TimedWinPort()
    reader = _reader(port)
    port.fail = True
    t0 = time.monotonic()
    reader.stop(0.5, settle_s=0.5)
    assert time.monotonic() - t0 < 0.25
    assert not reader.is_alive()
    assert isinstance(reader.error, OSError)


@pytest.mark.parametrize("how, want", [
    ("default", streaming._STOP_SETTLE_S),
    ("short", 0.005),
    ("zero", 0.0),
    ("from-callback", 0.0),
])
def test_stop_gives_the_reader_its_settle_within_drain_timeout(
        windows, monkeypatch, how, want):
    """stop() asks for _STOP_SETTLE_S of reading, never more than
    drain_timeout, and none when there is no drain (drain_timeout=0, or a
    stop() from the callback)."""
    asked = []
    real = streaming._PortReader.stop

    def spy(self, timeout, settle_s=0.0):
        asked.append(settle_s)
        return real(self, timeout, settle_s)

    monkeypatch.setattr(streaming._PortReader, "stop", spy)
    fake = _WinFakeSerial(on_start=_records(2), start_delay_s=_AFTER_START_S)
    sm = _st._manager(fake, channels=[0], sample_rate=10, format=2)
    first, done = threading.Event(), threading.Event()

    def cb(sample):
        if not first.is_set():
            first.set()
            if how == "from-callback":
                sm.stop()
                done.set()

    sm.start(callback=cb)
    assert first.wait(5.0)
    if how == "from-callback":
        assert done.wait(5.0)
    else:
        sm.stop(**{"default": {}, "short": {"drain_timeout": 0.005},
                   "zero": {"drain_timeout": 0}}[how])
    assert asked and asked[0] == want, asked


def test_the_settle_is_taken_out_of_the_drain(windows, caplog):
    """The reader's settle counts within drain_timeout: with drain_timeout
    equal to it, nothing is left for the drain after STOP, so the backlog is
    discarded and counted (with the settle on top, the drain would still
    deliver)."""
    fake = _WinFakeSerial(on_start=_records(2), start_delay_s=_AFTER_START_S)
    sm = _st._manager(fake, channels=[0], sample_rate=10, format=2)
    seen, first = [], threading.Event()

    def cb(sample):
        seen.append(sample)
        if len(seen) == 1:
            first.set()
            assert _until(sm._stop_event.is_set)

    sm.start(callback=cb)
    assert first.wait(5.0)
    sm.stop(drain_timeout=streaming._STOP_SETTLE_S)
    assert len(seen) == 1
    assert sm.stop_discarded_records == _N - 1
    logs = _drop_logs(caplog)
    assert len(logs) == 1 and "delivered 0 buffered samples" in logs[0], logs
    assert "drain_timeout (%g s) ran out" % streaming._STOP_SETTLE_S in logs[0]


def test_stop_reports_the_port_error_its_reader_ended_on(windows, caplog):
    """A port that failed by the time stop() has read the last records is
    reported by stop() itself: a worker that is busy or draining would not
    raise it."""
    class _Failing(_WinFakeSerial):
        __module__ = "serial.serialwin32"   # the Windows read path
        fail = False

        def read(self, n):
            if self.fail:
                raise OSError("the port went away")
            return _WinFakeSerial.read(self, n)

    fake = _Failing(on_start=_records(2), start_delay_s=_AFTER_START_S)
    sm = _st._manager(fake, channels=[0], sample_rate=10, format=2)
    first = threading.Event()
    sm.start(callback=lambda s: first.set())
    assert first.wait(5.0)
    fake.fail = True
    try:
        sm.stop()
    except Exception:       # STOP itself may fail on the same port
        pass
    msgs = [r.getMessage() for r in caplog.records]
    assert any("failed while stop() was reading the last records" in m
               and "the port went away" in m for m in msgs), msgs


# ------------------------------------------ pc#328 r6: one test per r5 finding
# Each was red at 82acd875 (r5's head); r5's finding number is in the name.

class _BlockingWinPort(_Recording):
    """A Windows pyserial port: read(n) waits up to its timeout (50 ms) for n
    bytes and returns what arrived by then, as the driver does."""
    __module__ = "serial.serialwin32"

    def __init__(self, data=b""):
        self._init_recording()
        self.data = bytearray(data)
        self.lock = threading.Lock()

    def feed_later(self, delay_s, data):
        def add():
            with self.lock:
                self.data += data
        threading.Timer(delay_s, add).start()

    @property
    def in_waiting(self):
        with self.lock:
            return len(self.data)

    def read(self, n=1):
        self._record(n, len(self.data))
        end = time.monotonic() + self._timeout
        while time.monotonic() < end and len(self.data) < n:
            time.sleep(0.002)
        with self.lock:
            out = bytes(self.data[:n])
            del self.data[:n]
        return out


class _QueuedScripted:
    """_ScriptedReader whose queued_bytes is what take() has yet to serve."""

    def __init__(self, items):
        self.items = list(items)
        self.dropped_bytes = 0

    @property
    def queued_bytes(self):
        return sum(len(d) for _g, d in self.items)

    def take(self, limit=None):
        return self.items.pop(0) if self.items else (False, b"")

    def raise_if_failed(self):
        pass

    def stop(self, timeout, settle_s=0.0):
        pass


def _ts(samples):
    return [round(s.timestamp * 1000) for s in samples]


def test_r5_0_a_late_worker_of_a_stopped_session_leaves_the_next_one_alone(windows):
    """A worker whose bootstrap resumes only after its session was stopped
    and a new one started must not drain or discard the new session's
    records (r5 #0: the new session lost all five)."""
    fake = _WinFakeSerial()
    sm = _st._manager(fake, channels=[0], sample_rate=10, format=2)
    old = sm._stop_event
    old.set()                                   # stop() signalled it
    fake.on_start = _records(2, n=5)
    sm.start()                                  # blocking; START seeds 5 records
    late = threading.Thread(target=sm._streaming_thread, args=(old,))
    late.start()
    late.join(5.0)
    assert _ts(sm.read(5, timeout=1.0)) == [1000, 1001, 1002, 1003, 1004]
    assert sm.stop_discarded_records == 0
    sm.stop()


def test_r5_1_a_reader_stopped_before_it_ever_read_never_reads(windows):
    """r5 #1: stop() with a settle time before the reader's thread ran: a
    late bootstrap then read the port (taking a later session's bytes)."""
    port = _Port(b"1000,2048\n")
    reader = streaming._PortReader(port)
    reader.stop(0.5, settle_s=0.02)
    time.sleep(0.05)                            # the settle time has passed
    reader.start()
    reader._thread.join(2.0)
    assert not reader.is_alive() and port.reads == [] and reader.queued_bytes == 0


def test_r5_2_drain_timeout_0_ends_delivery_when_stop_is_called(windows, monkeypatch):
    """r5 #2: with drain_timeout=0 the callback went on for STOP's whole
    round trip. Now at most the one sample already being handed over."""
    fake = _WinFakeSerial(on_start=_records(2, n=3000), start_delay_s=_AFTER_START_S)
    sm = _st._manager(fake, channels=[0], sample_rate=10, format=2)
    starts, first = [], threading.Event()

    def cb(sample):
        starts.append(time.monotonic())
        first.set()
        time.sleep(0.001)

    sm.start(callback=cb)
    assert first.wait(5.0)
    real = sm._comm.send_command

    def slow_stop(cmd, *a, **k):
        time.sleep(0.3)
        return real(cmd, *a, **k)

    monkeypatch.setattr(sm._comm, "send_command", slow_stop)
    called = time.monotonic()
    sm.stop(drain_timeout=0)
    assert len([t for t in starts if t > called]) <= 1, len(starts)


def test_r5_3_a_stop_from_the_callback_during_the_drain_ends_it(windows, caplog):
    """r5 #3: the drain went on after the callback itself called stop()."""
    fake = _WinFakeSerial(on_start=_records(2, n=_N), start_delay_s=_AFTER_START_S)
    sm = _st._manager(fake, channels=[0], sample_rate=10, format=2)
    seen, first = [], threading.Event()

    def cb(sample):
        seen.append(sample)
        if len(seen) == 1:
            first.set()
            assert _until(sm._stop_event.is_set)
        elif len(seen) == 5:
            sm.stop()

    sm.start(callback=cb)
    assert first.wait(5.0)
    sm.stop()
    assert len(seen) == 5
    assert sm.stop_discarded_records == _N - 5
    logs = _drop_logs(caplog)
    assert len(logs) == 1 and "the callback called stop()" in logs[0], logs


def test_r5_5_the_drain_deadline_counts_from_stops_reply(windows):
    """r5 #5: a callback still running when STOP was answered pushed the
    drain's deadline back by its own duration."""
    fake = _WinFakeSerial(on_start=_records(2, n=200), start_delay_s=_AFTER_START_S)
    sm = _st._manager(fake, channels=[0], sample_rate=10, format=2)
    seen, first = [], threading.Event()

    def cb(sample):
        seen.append(sample)
        if len(seen) == 1:
            first.set()
            assert _until(sm._stop_event.is_set)   # set once STOP is answered
            time.sleep(0.8)                         # longer than drain_timeout
        else:
            time.sleep(0.005)

    sm.start(callback=cb)
    assert first.wait(5.0)
    sm.stop(drain_timeout=0.5)
    assert len(seen) == 1, len(seen)


def test_r5_6_an_interrupt_while_the_reader_ends_still_ends_the_worker(windows, monkeypatch):
    """r5 #6: an interrupt inside the reader's join left the worker's event
    unset, so the worker polled an unread port forever."""
    fake = _WinFakeSerial(on_start=_records(2), start_delay_s=_AFTER_START_S)
    sm = _st._manager(fake, channels=[0], sample_rate=10, format=2)
    first = threading.Event()
    sm.start(callback=lambda s: first.set())
    assert first.wait(5.0)
    worker, reader = sm._thread, sm._reader
    real, calls = reader.stop, []

    def interrupted(*a, **k):
        calls.append(a)
        if len(calls) == 1:
            raise KeyboardInterrupt
        return real(*a, **k)

    monkeypatch.setattr(reader, "stop", interrupted)
    with pytest.raises(KeyboardInterrupt):
        sm.stop()
    assert sm._stop_event.is_set()
    assert _until(lambda: not worker.is_alive())
    sm.stop()
    assert sm._state == streaming.StreamState.STOPPED


def test_r5_7_read_takes_what_one_windows_read_brought_before_timing_out(windows):
    """r5 #7: one 50 ms read brought both records, and read() raised
    TimeoutError with the second already buffered."""
    port = _BlockingWinPort(_CSV_HEAD + b"1000,2048\n1001,2049\n")
    sm = _st._manager(port, channels=[0], sample_rate=10, format=2)
    sm._state = streaming.StreamState.RUNNING
    assert _ts(sm.read(2, timeout=0.01)) == [1000, 1001]


def test_r5_7_read_all_leaves_out_a_sample_read_after_its_window(windows):
    """r5 #7: read_all(0.01) returned a record that arrived 30 ms after the
    call. It is kept in the stream's buffer, not in the window's result."""
    port = _BlockingWinPort()
    port.feed_later(0.03, b"1000,2048\n")
    sm = _st._manager(port, channels=[0], sample_rate=10, format=2)
    sm._state = streaming.StreamState.RUNNING
    sm._read_buffer = _CSV_HEAD.decode()        # the header came earlier
    assert len(sm.read_all(0.01)) == 0
    assert _ts(sm._buffer) == [1000]


def test_r5_8_the_binary_sd_read_refuses_data_after_its_deadline(windows):
    """r5 #8: with timeout=0.01 a marker arriving 30 ms later was accepted
    (the 50 ms read returned it and the deadline was not checked again)."""
    port = _BlockingWinPort()
    port.feed_later(0.03, b"abc" + END_OF_FILE_MARKER)
    dev = object.__new__(NyquistDevice)
    dev._comm = types.SimpleNamespace(_serial=port)
    assert END_OF_FILE_MARKER not in dev._read_sd_response(0.01, False, echo=b"")


def test_r5_9_a_partial_record_before_a_gap_does_not_end_the_drain():
    """r5 #9: the drain took a partial chunk, found no whole record, and
    ended with whole records still queued behind the gap."""
    fake = _WinFakeSerial()
    sm = _st._manager(fake, channels=[0], sample_rate=10, format=2,
                      integer_units="raw")
    reader = _QueuedScripted([(False, _CSV_HEAD + b"1000,2048\n"),
                              (False, b"1001,20"),
                              (True, b"49\n1002,2050\n1003,2051\n")])
    sm._reader = reader
    seen = []
    sm._callback = seen.append
    session = streaming._SessionStop()
    session.deadline = time.monotonic() + 5.0
    session.set()
    sm._drain_after_stop(session, reader)
    assert _ts(seen) == [1000, 1002, 1003]


def test_r5_10_a_record_aligned_drop_skips_no_intact_record():
    """r5 #10: a drop of exactly one whole record made the parser skip to
    the next line end, discarding the intact record after it too."""
    fake = _WinFakeSerial()
    sm = _st._manager(fake, channels=[0], sample_rate=10, format=2,
                      integer_units="raw")
    sm._read_buffer = _CSV_HEAD.decode()
    reader = streaming._PortReader(port=None, cap=20)
    sm._reader = reader
    for rec in (b"1000,2048\n", b"1001,2048\n", b"1002,2048\n"):   # 1002 dropped
        reader._put(rec)
    got = []

    def drain_parser():
        for _ in range(10):
            s = sm._read_sample()
            if s is not None:
                got.append(s)
    drain_parser()
    reader._put(b"1003,2048\n1004,2048\n")
    drain_parser()
    assert _ts(got) == [1000, 1001, 1003, 1004] and reader.dropped_bytes == 10


@pytest.mark.parametrize("where", ["queue", "parser"])
def test_r5_11_every_discarded_byte_counts_wherever_it_waits(where):
    """r5 #11: the same two records counted 20 bytes in the reader's queue
    and 19 in the parser's buffer (its trailing line end was stripped)."""
    fake = _WinFakeSerial()
    sm = _st._manager(fake, channels=[0], sample_rate=10, format=2)
    data = b"1005,2048\n1006,2048\n"
    reader = streaming._PortReader(port=None)
    if where == "queue":
        reader._put(data)
    else:
        sm._read_buffer = data.decode()
    sm._reader = reader
    sm._count_discarded(0, "a test", reader)
    assert sm.stop_discarded_bytes == 20


def test_r5_12_a_callback_raising_systemexit_does_not_leave_the_reader_running(windows):
    """r5 #12: a BaseException that is not an Exception ended the worker
    without stopping the port reader, which went on reading."""
    fake = _WinFakeSerial(on_start=_records(2), start_delay_s=_AFTER_START_S)
    sm = _st._manager(fake, channels=[0], sample_rate=10, format=2)

    def cb(sample):
        raise SystemExit

    sm.start(callback=cb)
    worker, reader = sm._thread, sm._reader
    assert _until(lambda: not worker.is_alive())
    assert _until(lambda: not reader.is_alive())
    sm.stop()
