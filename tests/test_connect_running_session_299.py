"""#299: connecting to a board that is already running a session.

A script that dies mid-stream leaves the board streaming. Firmware v3.10.0
then refuses setup commands (-221) until the stream stops, so the next
connect() used to fail or come up half-configured. The policy (coordinator
decision B):

- connect() listens SILENTLY first (r6). The firmware writes nothing to
  USB unasked, so bytes that keep arriving are a stream pouring into THIS
  port: it is stopped (None/True) or the open is refused (False). What is
  heard is never parsed. A stop is confirmed only after the port goes
  quiet, by clean reads;
- on a quiet port the state is read with stream-safe queries in clean
  reply windows (two agreeing if anything was heard): a USB stream to this
  port (bit 4 with SYSTem:STReam:INTerface? at USB or USB+SD) is stopped;
  an UNKNOWN state is stopped only by stop_running=True;
- an SD-only recording or another transport's stream is left alone: the
  session is reported (session_active), the echo setter and the metadata
  query run as usual (firmware answers both mid-session, fw#1635), and
  stop_session() ends it when the caller decides to;
- connect(stop_running=True|False) overrides the default.

Every pin here is device-free: a scripted board answers the few commands
open() sends, and the tests read the recorded write log.
"""

import random
import time

import pytest

from daqifi._internal import comm as comm_mod
from daqifi._internal.comm import (REPLY_ERRQ, REPLY_IDN, REPLY_INT,
                                   SerialInterface, classify_reply_window,
                                   identity_line, parse_oper_condition)
from daqifi._internal.proto.DaqifiOutMessage_pb2 import DaqifiOutMessage
from daqifi.device import NyquistDevice
from daqifi.exceptions import CommandError
from daqifi.exceptions import ConnectionError as DAQiFiConnectionError

STOP = b"SYSTem:STReam:STOP\r\n"
COND = b"STATus:OPERation:CONDition?\r\n"
IFACE = b"SYSTem:STReam:INTerface?\r\n"
ECHO = b"SYSTem:ECHO -1\r\n"
ERRQ = b"SYSTem:ERRor?\r\n"
IDN = b"*IDN?\r\n"
IDN_LINE = "DAQiFi,Nq1,FAKESERIAL,01-02"
CMD_ERROR = b'**ERROR: -113, "Undefined header"\r\n'
CMD_ERROR_PLAIN = b'ERROR: -113, "Undefined header"\r\n'


def _varint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if not n:
            out.append(b)
            return bytes(out)
        out.append(b | 0x80)


def pb_frame(codes, ts=123456789, extra=None, raw_tail=b""):
    """One length-delimited DaqifiOutMessage, as the firmware's streaming
    encoder writes it: field 1 (timestamp), then field 2 (packed sint32
    channel codes), then ``raw_tail`` (encoded fields python-core's proto
    may not define, e.g. field 76)."""
    msg = DaqifiOutMessage()
    msg.msg_time_stamp = ts
    msg.analog_in_data.extend(codes)
    if extra:
        extra(msg)
    body = msg.SerializeToString() + raw_tail
    return _varint(len(body)) + body


def mask_field(mask):
    """fw#1346's field 76, analog_in_data_mask (varint), which the firmware
    adds to a frame missing a sample. Tag (76 << 3) | 0 = E0 04."""
    return b"\xe0\x04" + _varint(mask)


Q = "STATus:OPERation:CONDition?"

#: Stream filler: one real 8-channel frame, no newline, no "DAQiFi".
CHUNK = pb_frame([100, 200, 300, 400, 500, 600, 700, 800])


class _Board:
    """A serial port with a DAQiFi board behind it.

    `usb_stream`: a stream to this port is running, so every poll of
    in_waiting finds more bytes. `sd_logging` / `measuring`: the
    STATus:OPERation:CONDition? bits. `answers_cond=False` is firmware that
    does not answer it; `stop_works=False` a board that ignores STOP.
    `interface`: what SYSTem:STReam:INTerface? answers (0=USB, 1=WiFi, 2=SD,
    3=USB+SD; default from the session). `packet_on_write`: a slow stream
    whose next packet lands right after a command, i.e. inside its reply.
    `late_once`: bytes that arrive at the next poll only (leftovers of a
    reply still in flight). `timeout_on`: a line whose write times out.
    `echo`: the board echoes each command before its reply. `prompt`: what
    follows every reply. `split=(n, polls)`: a reply's first n bytes now,
    the rest `polls` later. `stop_hold_polls`: STOP holds the SCPI task
    that long (an SD close), delaying every reply. `packet_after`: stream
    bytes the board sends right after a given command. `idn_delay_polls`:
    the *IDN? reply's own delay. `once_after`: the same, for the first
    such command only. `timed`: per-reply wall-clock delays, see __init__.
    `answers_cond="error"` / `"error2"`: the
    query is unknown, so a SCPI error is printed and queued (`errq`).
    """

    def __init__(self, usb_stream=False, sd_logging=False, measuring=None,
                 answers_cond=True, stop_works=True, interface=None,
                 packet_on_write=b"", timeout_on=None,
                 refuses_midsession=False, reply_delay_polls=0,
                 error_on=None, chunk=None, chunk_every=1, echo=False,
                 prompt=b"", split=None, stop_hold_polls=0,
                 packet_after=None, idn_delay_polls=0, timed=None,
                 once_after=None):
        self.usb_stream = usb_stream
        self.sd_logging = sd_logging
        self.measuring = usb_stream if measuring is None else measuring
        self.answers_cond = answers_cond
        self.stop_works = stop_works
        self.interface = interface if interface is not None else (
            0 if usb_stream else 1 if self.measuring else 2)
        self.packet_on_write = packet_on_write
        self.timeout_on = timeout_on
        self.late_once = b""
        self.refuses_midsession = refuses_midsession
        self.reply_delay_polls = reply_delay_polls
        self.error_on = error_on
        self.chunk = CHUNK if chunk is None else chunk
        self._pending = []
        self.chunk_every = chunk_every
        self.echo = echo
        self.prompt = prompt
        self.split = split
        self.stop_hold_polls = stop_hold_polls
        self.packet_after = packet_after or {}
        self.once_after = dict(once_after or {})
        self.idn_delay_polls = idn_delay_polls
        # {line: [seconds, ...]}: the n-th reply to that line arrives that
        # long after its command, by the wall clock (0 = as usual).
        self.timed = {k: list(v) for k, v in (timed or {}).items()}
        self._timed = []
        self.errq = []
        self._busy_until = 0
        self._line = b""
        self._polls = 0
        self.written = []
        self.refused = []          # what the firmware would have queued
        self.is_open = True
        self.out_waiting = 0
        self._rx = bytearray()

    # -- what the firmware does with a line --------------------------------
    def _unknown(self):
        """The firmware's answer to a query it does not know."""
        self.errq.append(-113)
        self._later(CMD_ERROR if self.answers_cond == "error"
                    else CMD_ERROR_PLAIN)

    def _handle(self, line):
        self._line = line
        if line in self.packet_after:
            self._rx += self.packet_after[line]
        if line in self.once_after:
            self._rx += self.once_after.pop(line)
        if line == STOP.strip():
            self._busy_until = self._polls + self.stop_hold_polls
            if self.stop_works:
                self.usb_stream = self.sd_logging = self.measuring = False
        elif line == COND.strip():
            if self.answers_cond in ("error", "error2"):
                self._unknown()
            elif self.answers_cond:
                cond = (16 if self.measuring else 0) | (
                    1024 if self.sd_logging else 0)
                self._later(b"%d\r\n" % cond)
        elif line == IFACE.strip():
            if self.answers_cond in ("error", "error2"):
                self._unknown()
            elif self.answers_cond:
                self._later(b"%d\r\n" % self.interface)
        elif line == ERRQ.strip():
            code = self.errq.pop(0) if self.errq else 0
            self._later(b'%d,"%s"\r\n' % (
                code, b"Undefined header" if code else b"No error"))
        elif line == ECHO.strip():
            # Answered during a session since fw#1635; only the builds
            # between fw#1353 and fw#1635 refused it.
            if self.refuses_midsession and (self.measuring or self.sd_logging):
                self.refused.append((line, -221))
                self.errq.append(-221)
        elif line == b"*IDN?":
            self._later(IDN_LINE.encode() + b"\r\n",
                        self.idn_delay_polls or None)

    def _later(self, data, delay=None):
        """A reply, `reply_delay_polls` polls of in_waiting from now (or
        `delay`, or later still while a STOP holds the task), behind its
        echo and followed by the prompt."""
        delay = self.reply_delay_polls if delay is None else delay
        delay = max(delay, self._busy_until - self._polls)
        data = (self._line + b"\r\n" if self.echo else b"") + data + self.prompt
        if self.split and len(data) > self.split[0]:
            n, gap = self.split
            self._queue(data[:n], delay)
            self._queue(data[n:], delay + gap)
        else:
            self._queue(data, delay)

    def _queue(self, data, delay):
        seconds = self.timed.get(self._line)
        if seconds:
            wait = seconds.pop(0)
            if wait:
                self._timed.append([time.monotonic() + wait, data])
                return
        if delay > 0:
            self._pending.append([delay, data])
        else:
            self._rx += data

    # -- the pyserial surface ----------------------------------------------
    def write(self, data):
        data = bytes(data)
        if self.timeout_on is not None and data == self.timeout_on:
            raise comm_mod.serial.SerialTimeoutException("write timeout")
        if self.error_on is not None and data == self.error_on:
            self.error_on = None
            raise comm_mod.serial.SerialException("write failed")
        self.written.append(data)
        for line in data.replace(b"\r", b"\n").split(b"\n"):
            if line.strip():
                self._handle(line.strip())
        if self.measuring and self.packet_on_write:
            self._rx += self.packet_on_write
        return len(data)

    @property
    def in_waiting(self):
        self._polls += 1
        if self.usb_stream and self._polls % self.chunk_every == 0:
            self._rx += self.chunk
        for item in list(self._pending):
            item[0] -= 1
            if item[0] <= 0:
                self._rx += item[1]
                self._pending.remove(item)
        now = time.monotonic()
        for item in list(self._timed):
            if item[0] <= now:
                self._rx += item[1]
                self._timed.remove(item)
        if self.late_once:
            self._rx += self.late_once
            self.late_once = b""
        return len(self._rx)

    def read(self, n=1):
        out = bytes(self._rx[:n])
        del self._rx[:n]
        return out

    def readline(self):
        i = self._rx.find(b"\n")
        return self.read(i + 1 if i >= 0 else len(self._rx))

    def reset_input_buffer(self):
        self._rx.clear()

    def reset_output_buffer(self):
        pass

    def flush(self):
        pass

    def close(self):
        self.is_open = False


def _open(monkeypatch, board, stop_running=None, probe=True):
    monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: board)
    iface = SerialInterface("FAKEPORT")
    iface.probe_session = probe
    iface.stop_running = stop_running
    assert iface.open() is True
    return iface


# ===================================================================== comm

def test_a_usb_stream_pouring_in_is_stopped_before_any_query(monkeypatch):
    """r6: bytes that keep arriving while nothing was sent are a stream to
    this port. STOP is the first write; the port must go quiet, and only
    then is the state read, with clean windows (two agreeing: bytes were
    heard)."""
    board = _Board(usb_stream=True)
    iface = _open(monkeypatch, board)
    assert board.written == [STOP, COND, COND, ECHO]
    assert iface.session_streaming_here_at_open is False
    assert iface.session_stream_pouring_at_open is False
    assert iface.session_bytes_at_open > 0
    assert iface.session_stopped_at_open is True
    assert iface.session_active_at_open is False
    assert iface.session_condition_at_open == 0
    assert board.refused == []          # ECHO went to a stopped board


def test_an_sd_only_recording_is_left_running_and_reported(monkeypatch):
    board = _Board(sd_logging=True)
    iface = _open(monkeypatch, board)
    # No STOP; ECHO is answered, then the queue is checked (r5 #4).
    assert board.written == [COND, ECHO, ERRQ]
    assert board.sd_logging is True
    assert iface.session_stopped_at_open is False
    assert iface.session_active_at_open is True
    assert iface.session_streaming_here_at_open is False
    assert iface.session_condition_at_open == 1024
    assert iface.echo_disable_skipped is False
    assert board.refused == []


@pytest.mark.parametrize("interface", [1, 2])
def test_a_stream_to_another_transport_is_left_running(monkeypatch, interface):
    # Measuring, nothing arrives here, and the session's interface is WiFi
    # or SD: the stream is not to this port.
    board = _Board(measuring=True, interface=interface)
    iface = _open(monkeypatch, board)
    assert board.written == [COND, IFACE, ECHO, ERRQ]
    assert iface.session_active_at_open is True
    assert iface.session_streaming_here_at_open is False
    assert iface.session_condition_at_open == 16


@pytest.mark.parametrize("interface", [0, 3])
def test_a_slow_usb_stream_between_packets_is_stopped(monkeypatch, interface):
    """Review M2: a 1 Hz stream sends nothing in the listen windows, but
    the board measures with a USB interface, so the stream is to this port
    and was left behind."""
    board = _Board(measuring=True, interface=interface)
    iface = _open(monkeypatch, board)
    assert board.written == [COND, IFACE, STOP, COND, ECHO]
    assert board.measuring is False
    assert iface.session_stopped_at_open is True
    assert iface.session_active_at_open is False


def test_a_slow_usb_stream_is_kept_with_stop_running_false(monkeypatch):
    board = _Board(measuring=True, interface=0)
    iface = _open(monkeypatch, board, stop_running=False)
    assert STOP not in board.written and ECHO not in board.written
    assert board.measuring is True
    assert iface.session_active_at_open is True


def test_a_digit_line_inside_the_reply_is_never_taken_and_never_stops(
        monkeypatch):
    """Review L1: a frame whose samples hold a digits-only line lands
    before every reply. Every window is noisy, so nothing is parsed and the
    state is UNKNOWN: bytes alone never STOP by default, and the setup that
    would write into the stream is skipped."""
    noise = pb_frame(codes_for_bytes(b"\r\n1040\r\n"))
    board = _Board(measuring=True, interface=1,
                   packet_after={COND.strip(): noise, IFACE.strip(): noise})
    iface = _open(monkeypatch, board)
    assert STOP not in board.written
    assert set(board.written) == {COND}
    assert iface.session_condition_at_open is None
    assert iface.session_streaming_here_at_open is None
    assert iface.session_stream_pouring_at_open is True
    assert iface.echo_disable_skipped is True


def test_an_unknown_state_is_stopped_by_an_explicit_true(monkeypatch):
    board = _Board(measuring=True, interface=1, packet_after={
        COND.strip(): pb_frame(codes_for_bytes(b"\r\n1040\r\n"))})
    _open(monkeypatch, board, stop_running=True)
    assert STOP in board.written
    assert board.measuring is False


def test_an_error_reply_to_the_query_is_not_a_stream(monkeypatch):
    """Re-gate #1: firmware without the query answers a SCPI error; the
    default must not take it for stream bytes and STOP a recording."""
    board = _Board(sd_logging=True, answers_cond="error")
    iface = _open(monkeypatch, board)
    assert STOP not in board.written
    assert board.sd_logging is True
    assert iface.session_condition_at_open is None


def test_a_late_condition_reply_is_waited_for(monkeypatch):
    """Re-gate #2: a reply 200 ms after the query, past a 150 ms quiet gap,
    still counts: a recording must not read as idle."""
    board = _Board(sd_logging=True, reply_delay_polls=20)
    iface = _open(monkeypatch, board)
    assert iface.session_condition_at_open == 1024
    assert iface.session_active_at_open is True


@pytest.mark.parametrize("line", [COND, STOP])
def test_any_write_failure_in_the_probe_fails_the_open(monkeypatch, line):
    """Re-gate #3: not only a timeout."""
    board = _Board(sd_logging=True, error_on=line)
    monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: board)
    iface = SerialInterface("FAKEPORT")
    iface.probe_session = True
    iface.stop_running = True
    assert iface.open() is False
    assert iface.last_open_error is not None


def test_stop_running_true_on_an_idle_board_stopped_nothing(monkeypatch):
    """Re-gate #7: the flag means a session was found and is gone."""
    board = _Board()
    iface = _open(monkeypatch, board, stop_running=True)
    assert STOP in board.written
    assert iface.session_stopped_at_open is False


def test_an_ignored_stop_is_not_reported_as_stopped(monkeypatch):
    board = _Board(sd_logging=True, stop_works=False)
    iface = _open(monkeypatch, board, stop_running=True)
    assert iface.session_stopped_at_open is False
    assert iface.session_active_at_open is True


def test_close_does_not_restore_an_echo_it_never_disabled(monkeypatch):
    """Re-gate #6: with a stream kept on this port the echo setter was
    skipped, so close() writes nothing into the session."""
    board = _Board(measuring=True, interface=0)     # a slow stream, kept
    iface = _open(monkeypatch, board, stop_running=False)
    before = list(board.written)
    iface.close()
    assert board.written == before          # close() wrote nothing
    assert all(b"ECHO" not in w for w in board.written)
    assert board.is_open is False


def _verify_leaving(rx=b"", late=b""):
    def verify(port):
        port.write(b"*IDN?\r\n")
        port.readline()               # reads the reply, not the prompt
        port._rx += rx
        port.late_once = late
        return True
    return verify


def test_bytes_a_verify_left_are_not_a_stream(monkeypatch):
    """Review M1: a verify that leaves a prompt unread must not make the
    default stop an SD-only recording."""
    board = _Board(sd_logging=True)
    monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: board)
    iface = SerialInterface("FAKEPORT")
    iface.verify = _verify_leaving(rx=b"DAQIFI> ")
    iface.probe_session = True
    assert iface.open() is True
    assert STOP not in board.written
    assert board.sd_logging is True
    assert iface.session_bytes_at_open == 0
    assert iface.session_active_at_open is True


def test_bytes_that_stop_arriving_are_not_a_stream(monkeypatch):
    """Review M1: leftovers still in flight when verify returns are heard
    once; a stream keeps arriving, leftovers do not."""
    board = _Board(sd_logging=True)
    monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: board)
    iface = SerialInterface("FAKEPORT")
    iface.verify = (
        _verify_leaving(late=b"\r\nDAQIFI> "))
    iface.probe_session = True
    assert iface.open() is True
    assert iface.session_bytes_at_open > 0
    assert STOP not in board.written
    assert board.sd_logging is True
    assert iface.session_active_at_open is True


@pytest.mark.parametrize("line", [COND, STOP])
def test_a_write_timeout_in_the_probe_fails_the_open(monkeypatch, line):
    """Review L2: how much of the command landed is unknowable, so open()
    does not report a session it never confirmed."""
    board = _Board(usb_stream=(line == STOP), timeout_on=line)
    monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: board)
    iface = SerialInterface("FAKEPORT")
    iface.probe_session = True
    assert iface.open() is False
    assert iface.last_open_error is not None
    assert board.is_open is False


def test_stop_running_true_stops_even_a_quiet_recording(monkeypatch):
    board = _Board(sd_logging=True)
    iface = _open(monkeypatch, board, stop_running=True)
    assert board.written == [COND, STOP, COND, ECHO]
    assert board.sd_logging is False
    assert iface.session_stopped_at_open is True
    assert iface.session_active_at_open is False


def test_stop_running_false_never_stops_and_writes_only_stream_safe_queries(
        monkeypatch):
    """A slow USB stream kept: only the two stream-safe queries."""
    board = _Board(measuring=True, interface=0)
    iface = _open(monkeypatch, board, stop_running=False)
    assert board.written == [COND, IFACE]
    assert board.measuring is True
    assert iface.session_active_at_open is True
    assert iface.session_streaming_here_at_open is True
    assert iface.echo_disable_skipped is True


def test_r6_stop_running_false_refuses_a_pouring_port_writing_nothing(
        monkeypatch):
    """r6: a stream pouring in cannot be read past without stopping it, so
    stop_running=False refuses the open, writes nothing and releases the
    port."""
    board = _Board(usb_stream=True)
    monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: board)
    iface = SerialInterface("FAKEPORT")
    iface.probe_session = True
    iface.stop_running = False
    assert iface.open() is False
    assert board.written == []
    assert board.is_open is False
    assert isinstance(iface.last_open_error, DAQiFiConnectionError)
    assert iface.last_open_error.session_stream_pouring is True
    assert "stop_running=True" in str(iface.last_open_error)


def test_an_idle_board_gets_the_query_then_the_echo_setter(monkeypatch):
    board = _Board()
    iface = _open(monkeypatch, board)
    assert board.written == [COND, ECHO]
    assert iface.session_active_at_open is False
    assert iface.session_stopped_at_open is False


def test_firmware_without_the_condition_query_still_connects(monkeypatch):
    board = _Board(answers_cond=False)
    iface = _open(monkeypatch, board)
    assert board.written == [COND, ECHO]
    assert iface.session_condition_at_open is None
    assert iface.session_active_at_open is None      # unknown, not idle
    assert iface.session_stream_pouring_at_open is False   # a quiet port


def test_without_the_probe_open_is_byte_identical(monkeypatch):
    """Discovery builds its own SerialInterface and never sets the probe:
    its wire must not change, whatever the board is doing."""
    board = _Board(usb_stream=True)
    iface = _open(monkeypatch, board, probe=False)
    assert board.written == [ECHO]
    assert iface.session_stopped_at_open is False
    assert iface.session_active_at_open is False


def test_the_probe_is_off_by_default():
    iface = SerialInterface("FAKEPORT")
    assert iface.probe_session is False
    assert iface.stop_running is None


def test_open_resets_what_the_last_open_found(monkeypatch):
    board = _Board(measuring=True, interface=0)
    iface = _open(monkeypatch, board, stop_running=False)
    assert iface.session_active_at_open is True
    assert iface.echo_disable_skipped is True
    iface.close()
    # The next open() does not probe, so only its reset can clear them.
    iface.probe_session = False
    board2 = _Board()
    monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: board2)
    assert iface.open() is True
    assert iface.session_bytes_at_open == 0
    assert iface.session_streaming_here_at_open is False
    assert iface.session_condition_at_open is None
    assert iface.session_active_at_open is False
    assert iface.echo_disable_skipped is False


@pytest.mark.parametrize("raw, want", [
    (b"1040\r\n", 1040),
    (b"STATus:OPERation:CONDition?\r\n16\r\n", 16),      # echo still on
    (b"DAQiFi> 0\r\n", 0),
    (b"0\r\n16\r\n", 16),                            # the reply follows a stale value
    (b"16\r\n1", 16),                               # a fragment is not a line
    (b"", None),
    (b"-221\r\n", None),
    ("16\n²", 16),                                 # non-ASCII digit
    (b"abc\r\n", None),
    (None, None),
])
def test_parse_oper_condition(raw, want):
    assert parse_oper_condition(raw) == want


# =================================================================== device

def _connect(monkeypatch, board, **kw):
    monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: board)
    calls = []
    monkeypatch.setattr(NyquistDevice, "refresh_metadata",
                        lambda self, timeout=2.0: calls.append(timeout))
    dev = NyquistDevice.connect("FAKEPORT", **kw)
    return dev, calls


def test_connect_reports_a_recording_and_reads_the_metadata(monkeypatch):
    """L3: firmware answers the echo setter and SYSInfoPB? during a session
    (fw#1635), so a recording does not cost the caller either."""
    board = _Board(sd_logging=True)
    dev, calls = _connect(monkeypatch, board)
    assert dev.is_connected
    assert dev.session_active is True
    assert dev.session_condition == 1024
    assert dev.session_stopped_at_connect is False
    assert ECHO in board.written
    assert calls == [2.0]
    assert dev.last_metadata_refresh_error is None
    assert board.refused == []
    assert dev._device_info["idn"] == IDN_LINE


def test_stop_session_ends_it_and_finishes_the_setup(monkeypatch):
    board = _Board(sd_logging=True)
    dev, calls = _connect(monkeypatch, board)
    board.written.clear()
    dev.stop_session()
    assert board.written == [STOP, COND, ECHO]    # ECHO only once idle
    assert board.sd_logging is False
    assert dev.session_active is False
    assert dev.session_condition == 0
    assert calls == [2.0, 2.0]          # at connect, and after the stop
    assert dev.last_metadata_refresh_error is None


def test_stop_session_raises_when_the_board_keeps_running(monkeypatch):
    board = _Board(sd_logging=True, stop_works=False,
                   refuses_midsession=True)
    dev, _ = _connect(monkeypatch, board)
    board.refused.clear()        # a pre-fw#1635 build refused connect's ECHO
    board.written.clear()
    with pytest.raises(CommandError, match="still reports a session"):
        dev.stop_session()
    assert dev.session_active is True
    assert dev.session_condition == 1024
    assert board.written == [STOP, COND]          # review L4: no refused ECHO
    assert board.refused == []


def test_stop_session_without_a_readable_condition_is_not_confirmed(
        monkeypatch):
    """Review L4: a lost reply is not a confirmed stop."""
    board = _Board(sd_logging=True)
    dev, _ = _connect(monkeypatch, board)
    board.answers_cond = False
    # The read waits out an SD close (r3 #3); keep the test short.
    monkeypatch.setattr(SerialInterface, "SESSION_STOP_CONFIRM_S", 0.5)
    board.written.clear()
    with pytest.raises(CommandError, match="not confirmed"):
        dev.stop_session()
    assert board.written == [STOP, COND]


def test_connect_stops_a_usb_stream_by_default(monkeypatch):
    board = _Board(usb_stream=True)
    dev, calls = _connect(monkeypatch, board)
    assert board.written[:1] == [STOP]
    assert dev.session_stopped_at_connect is True
    assert dev.session_active is False
    assert calls == [2.0]


def test_r6_connect_false_with_a_pouring_port_raises_and_releases_it(
        monkeypatch):
    """r6 residual (b): with stop_running=False and a stream pouring in,
    the board cannot be identified without stopping it: connect raises,
    names the cure, writes nothing and releases the port."""
    board = _Board(usb_stream=True)
    monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: board)
    with pytest.raises(DAQiFiConnectionError) as info:
        NyquistDevice.connect("FAKEPORT", stop_running=False)
    assert info.value.session_stream_pouring is True
    assert info.value.session_condition is None
    assert "stop_running=True" in str(info.value)
    assert board.written == []
    assert board.usb_stream is True
    assert board.is_open is False


def test_a_sample_is_never_taken_for_the_identity(monkeypatch):
    """Re-gate #5: a CSV row of a slow stream kept on this port lands
    before the *IDN? reply. That window is noisy and is retried; the
    identity comes from clean windows."""
    board = _Board(measuring=True, interface=0, reply_delay_polls=3,
                   once_after={b"*IDN?": b"12.500,1.25,3.50\r\n"})
    dev, _ = _connect(monkeypatch, board, stop_running=False)
    assert dev._device_info["idn"] == IDN_LINE
    assert dev.session_active is True


@pytest.mark.parametrize("bad", [0, 1, "yes"])
def test_stop_running_must_be_none_or_a_bool(monkeypatch, bad):
    opened = []
    monkeypatch.setattr(comm_mod.serial, "Serial",
                        lambda *a, **k: opened.append(1))
    with pytest.raises(TypeError):
        NyquistDevice.connect("FAKEPORT", stop_running=bad)
    assert opened == []


# ============================================ round-3 gate, one per finding

def test_r3_0_a_fragmented_echo_is_not_a_stream(monkeypatch):
    """r3 #0: half an echo, then a pause, is not stream bytes; the default
    must not STOP the recording."""
    board = _Board(sd_logging=True, echo=True, split=(7, 20))
    iface = _open(monkeypatch, board)
    assert STOP not in board.written
    assert board.sd_logging is True
    assert iface.session_condition_at_open == 1024


def test_r3_0_an_unterminated_digit_is_not_a_confirmed_stop(monkeypatch):
    """r3 #0: `1`, then 200 ms later `024`, is 1024, not 1: an ignored STOP
    must not read as a confirmed one."""
    board = _Board(sd_logging=True)
    dev, _ = _connect(monkeypatch, board)
    board.stop_works = False
    board.split = (1, 20)
    with pytest.raises(CommandError, match="still reports a session"):
        dev.stop_session()
    assert dev.session_condition == 1024


@pytest.mark.parametrize("kw", [dict(prompt=b"daqifi> "),
                                dict(answers_cond="error2")],
                         ids=["lowercase-prompt", "plain-ERROR"])
def test_r3_1_prompt_and_error_variants_never_stop(monkeypatch, kw):
    """r3 #1: forms the library already supports are not stream bytes."""
    board = _Board(sd_logging=True, **kw)
    _open(monkeypatch, board)
    assert STOP not in board.written
    assert board.sd_logging is True
    if kw.get("answers_cond") == "error2":
        assert board.written.count(COND) == 1     # a refusal, at once


def test_r3_2_a_prompt_in_flight_across_both_windows_is_not_a_stream(
        monkeypatch):
    """r3 #2: the rest of verify's prompt lands in both listen windows.
    Bytes only make the reads noisy; the state says SD only, so no STOP."""
    board = _Board(sd_logging=True)

    def verify(port):
        port.write(IDN)
        port.readline()
        port._pending += [[27, b"DAQ"], [33, b"IFI> "]]
        return True
    monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: board)
    iface = SerialInterface("FAKEPORT")
    iface.verify = verify
    iface.probe_session = True
    assert iface.open() is True
    assert STOP not in board.written
    assert board.sd_logging is True
    assert iface.session_condition_at_open == 1024
    assert iface.session_stopped_at_open is False


def test_r3_3_a_slow_sd_close_is_waited_out_by_stop_session(monkeypatch):
    """r3 #3: STOP holds the SCPI task ~1.5 s closing the file (inside the
    firmware's 5 s bound); the condition reply is waited for."""
    board = _Board(sd_logging=True, stop_hold_polls=150)
    dev, _ = _connect(monkeypatch, board)
    dev.stop_session()
    assert dev.session_condition == 0
    assert dev.session_active is False


def test_r3_3_a_slow_sd_close_is_waited_out_by_connect(monkeypatch):
    board = _Board(sd_logging=True, stop_hold_polls=150)
    dev, _ = _connect(monkeypatch, board, stop_running=True)
    assert dev.session_stopped_at_connect is True
    assert dev._device_info["idn"] == IDN_LINE


def test_r3_4_a_refused_probe_leaves_no_error_queued(monkeypatch):
    """r3 #4: the probe's -113 is popped, so the next setter's
    SYSTem:ERRor? reads only its own result."""
    board = _Board(answers_cond="error")
    board.errq.append(-200)            # one already queued: popped to empty
    _open(monkeypatch, board)
    assert ERRQ in board.written
    assert board.errq == []


def test_r3_5_an_ignored_stop_keeps_a_slow_usb_stream_here(monkeypatch):
    """r3 #5: after an ignored STOP the state is read again (bit 4, then
    the interface), so the stream is still known to be here: the identity
    comes from a clean window, never from a CSV row, and nothing is set
    up."""
    board = _Board(measuring=True, interface=0, stop_works=False,
                   once_after={b"*IDN?": b"12.500,1.25,3.50\r\n"},
                   idn_delay_polls=30)
    dev, calls = _connect(monkeypatch, board)
    assert dev._device_info["idn"] == IDN_LINE
    assert dev.session_active is True
    assert ECHO not in board.written
    assert calls == []


def test_r3_6_a_binary_frame_holding_daqifi_is_not_the_identity(monkeypatch):
    """r3 #6: a protobuf frame whose samples spell `DAQiFi,\\n`, landing
    before the *IDN? reply of a slow stream kept on this port."""
    frame = bytes.fromhex("1908c6ecd8e30412084441516946692c0a2a020000aa0202ffff")
    board = _Board(measuring=True, interface=0, reply_delay_polls=5,
                   once_after={b"*IDN?": frame})
    dev, _ = _connect(monkeypatch, board, stop_running=False)
    assert dev._device_info["idn"] == IDN_LINE
    assert dev.session_active is True


def test_r3_7_an_echo_failure_does_not_hide_a_confirmed_stop(monkeypatch):
    board = _Board(sd_logging=True)
    dev, _ = _connect(monkeypatch, board)
    board.error_on = ECHO
    dev.stop_session()
    assert dev.session_active is False
    assert dev.session_condition == 0
    assert dev._comm.last_echo_error is not None


# ================================ round-4 gate: real frames (#299 r5)
#
# The firmware writes stream data and SCPI replies through the same
# all-or-nothing, mutex-guarded UsbCdc_WriteToBuffer, so a reply lands
# between whole stream writes (V). Each write is assumed to hold whole
# DaqifiOutMessage frames (I; the hardware run is its check). These boards
# send real frames and put each reply right after one.

def codes_for_bytes(data):
    """sint32 codes whose zigzag varints are exactly ``data`` (each byte
    below 0x80 is a one-byte varint), so a frame's packed field 2 holds
    those bytes verbatim."""
    assert all(b < 0x80 for b in data)
    return [b // 2 if b % 2 == 0 else -(b + 1) // 2 for b in data]


class _PacedBoard(_Board):
    """A board streaming real 8-channel frames at ``rate`` bytes/s of wall
    clock, with each reply ``reply_delay_s`` behind its command, landing
    between two whole frames. Random 12-bit codes, so frames end in every
    kind of byte: binary, printable, ASCII digit."""

    def __init__(self, rate, seed, reply_delay_s=0.02, channels=8,
                 mask=False, **kw):
        super().__init__(**kw)
        self.mask = mask
        self.rate = rate
        self.rng = random.Random(seed)
        self.channels = channels
        self.reply_delay_s = reply_delay_s
        self.t0 = time.monotonic()
        self.sent_bytes = 0
        self.ts = self.rng.randrange(1 << 28)
        self._timed = []           # [release time, bytes]

    def _frame(self):
        self.ts += 1000
        # With `mask`, every frame carries field 76, so the frame right
        # before each reply does too.
        tail = mask_field(self.rng.randrange(1, 255)) if self.mask else b""
        return pb_frame([self.rng.randrange(4096)
                         for _ in range(self.channels)], ts=self.ts,
                        raw_tail=tail)

    def _queue(self, data, delay):
        # Replies by wall clock; a STOP's hold still adds its polls.
        self._timed.append([time.monotonic() + self.reply_delay_s
                            + 0.01 * max(delay, 0), data])

    def _release(self, upto):
        for item in sorted(self._timed, key=lambda x: x[0]):
            if item[0] <= upto:
                self._rx += item[1]
                self._timed.remove(item)

    @property
    def in_waiting(self):
        self._polls += 1
        now = time.monotonic()
        if self.usb_stream:
            while self.t0 + self.sent_bytes / self.rate <= now:
                at = self.t0 + self.sent_bytes / self.rate
                self._release(at)          # a reply lands between frames
                frame = self._frame()
                self._rx += frame
                self.sent_bytes += len(frame)
        else:
            self.t0 = now
            self.sent_bytes = 0
        self._release(now)
        if self.late_once:
            self._rx += self.late_once
            self.late_once = b""
        return len(self._rx)


@pytest.mark.parametrize("mask", [False, True], ids=["plain", "field76"])
@pytest.mark.parametrize("rate", [20_000, 400_000, 800_000])
def test_r4_default_connect_stops_a_real_usb_stream_at_any_rate(
        monkeypatch, rate, mask):
    """Round-4 finding: on real frames the old in-band parse took a frame's
    digit tail for candidates, the state read UNKNOWN, and the default
    stopped 3/5 at 20 kB/s down to 0/5 at 800 kB/s. r6: the silent listen
    finds the stream pouring in, STOP is the first write (no reply is ever
    parsed during the stream), and it stops 5/5 at every rate."""
    results = []
    for seed in range(5):
        board = _PacedBoard(rate, seed, usb_stream=True, mask=mask)
        dev, _ = _connect(monkeypatch, board)
        results.append((board.written[0] == STOP,
                        dev._comm.session_streaming_here_at_open,
                        dev.session_stopped_at_connect,
                        dev.session_condition))
        dev._comm.close()
    assert results == [(True, False, True, 0)] * 5, results


def test_r4_an_sd_only_recording_with_no_bytes_is_left_running(
        monkeypatch):
    board = _PacedBoard(20_000, 0, sd_logging=True)
    dev, _ = _connect(monkeypatch, board)
    assert STOP not in board.written
    assert dev.session_active is True
    assert dev.session_condition == 1024


#: Last-channel codes whose frame ends in an ASCII digit (3300 -> '3',
#: 3400 -> '5', 3700 -> '9') or another printable byte (2500 -> "'",
#: 4000 -> '>'). The old parse glued that tail onto the reply: 16 read as
#: 516, the interface 0 as 30 or 90.
TAIL_CODES = [3400, 3300, 3700, 2500, 4000]


@pytest.mark.parametrize("code", TAIL_CODES)
def test_r5_a_frame_tail_never_glues_onto_the_reply(monkeypatch, code):
    frame = pb_frame([1200, 1500, 1600, 1700, 1800, 1900, 2000, code])
    board = _Board(usb_stream=True, chunk=frame, chunk_every=3,
                   reply_delay_polls=3)
    dev, _ = _connect(monkeypatch, board)
    assert STOP in board.written
    assert dev._comm.session_streaming_here_at_open is False
    assert dev.session_stopped_at_connect is True
    assert dev.session_condition == 0
    assert dev.session_active is False


@pytest.mark.parametrize("code", TAIL_CODES)
def test_r6_a_pouring_usb_plus_sd_session_is_stopped_recording_and_all(
        monkeypatch, code):
    """r6 residual (a): a USB+SD session whose host went away pours into
    the port, so the default STOP also ends its SD recording."""
    frame = pb_frame([1200, 1500, 1600, 1700, 1800, 1900, 2000, code])
    board = _Board(usb_stream=True, sd_logging=True, interface=3,
                   chunk=frame, chunk_every=3, reply_delay_polls=3)
    iface = _open(monkeypatch, board)
    assert board.written[0] == STOP
    assert board.sd_logging is False
    assert iface.session_stopped_at_open is True
    assert iface.session_condition_at_open == 0


def test_r6_an_ignored_stop_on_a_pouring_port_is_not_confirmed(monkeypatch):
    """r6: confirming a stop needs the port to go quiet. A board that
    ignores STOP keeps pouring frames ending in '5'; nothing after the STOP
    is parsed, and connect raises with the port released."""
    frame = pb_frame([1200, 1500, 1600, 1700, 1800, 1900, 2000, 3400])
    board = _Board(usb_stream=True, chunk=frame, stop_works=False)
    monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: board)
    with pytest.raises(DAQiFiConnectionError, match="did not stop") as info:
        NyquistDevice.connect("FAKEPORT")
    assert info.value.session_stream_pouring is True
    assert board.written == [STOP]
    assert board.is_open is False


def test_r6_an_ignored_stop_on_a_slow_stream_raises_from_stop_session(
        monkeypatch):
    board = _Board(measuring=True, interface=0, stop_works=False)
    dev, _ = _connect(monkeypatch, board, stop_running=False)
    with pytest.raises(CommandError, match="still reports a session"):
        dev.stop_session()
    assert dev.session_condition == 16
    assert dev.session_active is True


def test_r5_digits_and_daqifi_inside_a_frame_are_never_a_reply(monkeypatch):
    """A frame whose packed samples spell a digit line and a whole identity
    line lands before a reply: neither is read."""
    inside = b"\r\n1040\r\nDAQiFi,Nq9,EVIL,99-99\r\n7\r\n"
    frame = pb_frame(codes_for_bytes(inside))
    assert classify_reply_window(frame + b"16\r\n", Q, REPLY_INT) == (
        "noisy", None)
    assert classify_reply_window(frame + IDN_LINE.encode() + b"\r\n",
                                 "*IDN?", REPLY_IDN) == ("noisy", None)
    board = _Board(measuring=True, interface=0, reply_delay_polls=4,
                   once_after={COND.strip(): frame, b"*IDN?": frame})
    dev, _ = _connect(monkeypatch, board, stop_running=False)
    assert dev._device_info["idn"] == IDN_LINE
    assert dev.session_condition == 16
    assert dev.session_active is True


def test_r6_a_window_holding_any_frame_byte_is_noisy_never_parsed():
    """r6: only a window that is echo, prompt and the reply line is parsed;
    a frame byte anywhere before the reply line makes it noisy."""
    for raw in [CHUNK + b"16\r\n", b"16" + CHUNK + b"\r\n",
                b"STATus:OPERation:CONDition?\r\n" + CHUNK + b"1024\r\n",
                b"1040,16,3.50\r\n16\r\n", b"\x00\r\n16\r\n"]:
        assert classify_reply_window(raw, Q, REPLY_INT) == ("noisy", None), raw
    for raw, want in [(b"16\r\n", "16"), (b"0\r\nDAQIFI> ", "0"),
                      (b"STATus:OPERation:CONDition?\r\n1024\r\n" + CHUNK,
                       "1024"),            # bytes after the reply line
                      (b"\r\ndaqifi> 16\r\n", "16")]:
        assert classify_reply_window(raw, Q, REPLY_INT) == ("clean", want), raw
    assert classify_reply_window(b"10", Q, REPLY_INT) == ("pending", None)
    assert classify_reply_window(b"-113\r\n", Q, REPLY_INT) == (
        "clean", "-113")


def test_r5_a_csv_usb_stream_is_read_and_stopped(monkeypatch):
    """A CSV stream: rows hold commas, so none is a candidate; the reply
    line between rows is read and the stream to this port is stopped."""
    board = _Board(usb_stream=True, chunk=b"1040,16,3.50\r\n",
                   chunk_every=2, reply_delay_polls=3)
    dev, _ = _connect(monkeypatch, board)
    assert STOP in board.written
    assert dev.session_stopped_at_connect is True
    assert dev.session_condition == 0


@pytest.mark.parametrize("answers", ["error", "error2"],
                         ids=["ERROR", "plain-ERROR"])
def test_r5_a_refused_probe_on_a_noisy_port_leaves_no_error(
        monkeypatch, answers):
    """An error line seen only in noisy windows (a slow stream's frame
    lands before every reply) is a refusal too: it is popped, so the
    retries do not leave six -113s queued."""
    board = _Board(measuring=True, interface=0, answers_cond=answers,
                   packet_after={COND.strip(): CHUNK})
    iface = _open(monkeypatch, board)
    assert iface.session_condition_at_open is None
    assert ERRQ in board.written
    assert board.errq == []


class _CondButNoInterface(_Board):
    """Firmware v3.0 to v3.1.x: answers STATus:OPERation:CONDition? but not
    SYSTem:STReam:INTerface?."""

    def _handle(self, line):
        if line == IFACE.strip():
            self._line = line
            self.errq.append(-113)
            self._later(CMD_ERROR)
            return
        super()._handle(line)


def test_r5_firmware_without_the_interface_query_leaves_no_error(
        monkeypatch):
    board = _CondButNoInterface(measuring=True, interface=0)
    iface = _open(monkeypatch, board)
    assert board.errq == []
    assert iface.session_condition_at_open == 16
    assert iface.session_streaming_here_at_open is None   # unknown
    assert STOP not in board.written


def test_r5_session_active_is_unknown_not_false_when_unread(monkeypatch):
    """A pouring port is stopped; if its state then cannot be read (older
    firmware answers the condition query with an error), session_active is
    None (unknown), never False."""
    board = _Board(usb_stream=True, answers_cond="error")
    dev, _ = _connect(monkeypatch, board)
    assert board.written[0] == STOP
    assert dev.session_condition is None
    assert dev.session_active is None
    assert dev.session_stopped_at_connect is False      # not confirmed


def test_r5_session_active_is_unknown_without_the_condition_query(
        monkeypatch):
    board = _Board(answers_cond=False)
    dev, _ = _connect(monkeypatch, board)
    assert dev.session_condition is None
    assert dev.session_active is None


class _PatternBoard(_PacedBoard):
    """Test pattern 1 (SYSTem:STReam:TEST:PATtern 1): one channel whose
    code counts up one per frame, ``(ticks + channel) % 4096``, at 100 Hz,
    DIO off, so every frame ends with the code's varint (hardware run on
    0ef53fb3: codes 3192 and 2292 read UNKNOWN, then connect() raised)."""

    def __init__(self, start_code, **kw):
        self.code = start_code
        sample = pb_frame([start_code], ts=1 << 27)
        super().__init__(rate=100 * len(sample), seed=0, channels=1, **kw)

    def _frame(self):
        self.ts += 1000
        self.code = (self.code + 1) % 4096
        return pb_frame([self.code], ts=self.ts)


@pytest.mark.parametrize("start_code", [3192, 2292, 3400, 2500])
def test_r5_pattern_1_at_100_hz_is_read_and_stopped(
        monkeypatch, start_code):
    board = _PatternBoard(start_code, usb_stream=True)
    dev, _ = _connect(monkeypatch, board)        # must not raise
    assert board.written[0] == STOP              # nothing parsed before
    assert dev._comm.session_streaming_here_at_open is False
    assert dev.session_stopped_at_connect is True
    assert dev.session_condition == 0
    assert dev.session_active is False
    assert board.usb_stream is False


def test_r5_an_unreadable_port_raises_with_the_stream_named(monkeypatch):
    """Bytes heard, state unknown, and no identity: connect() raises, says
    a stream may still reach the port, and carries what it found."""
    board = _Board(usb_stream=True, answers_cond=False,
                   idn_delay_polls=10 ** 9)
    monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: board)
    monkeypatch.setattr(NyquistDevice, "refresh_metadata",
                        lambda self, timeout=2.0: None)
    with pytest.raises(DAQiFiConnectionError) as info:
        NyquistDevice.connect("FAKEPORT")
    err = info.value
    assert err.session_stream_pouring is True
    assert err.session_condition is None
    assert "stop_running=True" in str(err)
    assert board.is_open is False                 # the port is released


# ================================ r5/r6: one pin per rule



@pytest.mark.parametrize("code", TAIL_CODES)
def test_r5_short_frames_with_field_76_still_stop(monkeypatch, code):
    """Frames missing a sample (a T1 ARDY miss) carry field 76; the reply
    lands right after one, and the stream is still read and stopped."""
    frame = pb_frame([1200, 1500, 1600, 1700, 1800, 1900, code],
                     raw_tail=mask_field(0x7F))
    board = _Board(usb_stream=True, chunk=frame, chunk_every=3,
                   reply_delay_polls=3)
    dev, _ = _connect(monkeypatch, board)
    assert STOP in board.written
    assert dev._comm.session_streaming_here_at_open is False
    assert dev.session_condition == 0


def test_r6_a_stale_value_before_the_query_is_discarded(monkeypatch):
    """A leftover reply (`0`) arriving just after the listen ends, before
    the first query, is drained by the silence required before each write:
    it is never read as the (slower) reply."""
    board = _Board(sd_logging=True, reply_delay_polls=10)
    listen = SerialInterface._listen

    def listen_then_leftover(self):
        found = listen(self)
        board._timed.append([time.monotonic() + 0.02, b"0\r\n"])
        return found
    monkeypatch.setattr(SerialInterface, "_listen", listen_then_leftover)
    iface = _open(monkeypatch, board)
    assert iface.session_condition_at_open == 1024
    assert board.written[:2] == [COND, COND]    # heard: two agreeing
    assert STOP not in board.written


def test_r5_the_listen_window_began_inside_a_line(monkeypatch):
    """What the listen heard began mid-row ("77", the rest of the row in
    the next read): that row is not a reply, so one more read is not
    needed to outvote it."""
    board = _Board(sd_logging=True, packet_after={COND.strip(): b"\r\n"})
    board.late_once = b"77"               # arrives in the listen window
    iface = _open(monkeypatch, board)
    assert iface.session_condition_at_open == 1024
    assert board.written == [COND, COND, ECHO, ERRQ]


@pytest.mark.parametrize("decoy", [
    b"\x12\x05\r\nDAQiFi,Nq9,EVIL,99-99\r\n",   # behind binary
    b"DAQiFi,partial\r\n",                      # too few fields
    b"DAQiFi,Nq1,,01-02\r\n",                   # a blank field
    b"12.500,1.25,3.50\r\n",                    # a CSV row
], ids=["binary", "short", "blank", "csv"])
def test_r5_only_a_whole_clean_identity_is_taken(monkeypatch, decoy):
    board = _Board(measuring=True, interface=0, idn_delay_polls=20,
                   once_after={b"*IDN?": decoy})
    dev, _ = _connect(monkeypatch, board, stop_running=False)
    assert dev._device_info["idn"] == IDN_LINE


def test_r5_a_reply_at_the_end_of_the_bytes_is_not_waited_past(monkeypatch):
    """A whole reply line ends the window at once, not at the 1 s cap."""
    board = _Board(sd_logging=True)
    iface = _open(monkeypatch, board)
    start = time.monotonic()
    value, _ = iface._read_state(Q, 0xFFFF)
    assert value == 1024
    assert time.monotonic() - start < 0.6


def test_r5_an_identity_inside_an_invalid_frame_is_not_taken(monkeypatch):
    """14 channels whose small codes spell a whole identity line, in a
    frame that fails validation: its first bytes make the window noisy."""
    inside = b"DAQiFi,Nq9,EVIL,99\r\n"
    bad = pb_frame(codes_for_bytes(inside), raw_tail=b"\x0d\x00\x00\x00\x00")
    board = _Board(measuring=True, interface=0, idn_delay_polls=20,
                   once_after={b"*IDN?": bad})
    dev, _ = _connect(monkeypatch, board, stop_running=False)
    assert dev._device_info["idn"] == IDN_LINE


# ============================== r6: silent listen, clean windows (#299)
#
# The firmware writes nothing to USB unasked, so before anything is sent a
# byte is a live stream to this port or a stale host-side leftover. The
# probe listens silently, never parses what it hears, and on a quiet port
# parses only clean reply windows.

class _SlowStream(_Board):
    """A USB stream of ``hz`` frames a second by the wall clock (the
    firmware's slowest is 1 Hz), the first ``first_s`` after the board is
    made. With ``split``, each frame's first ``split`` bytes arrive 50 ms
    before the rest (a host read that cuts it). With ``step``, one-channel
    frames of code 100 whose timestamp advances ``step`` a frame."""

    def __init__(self, hz, first_s=0.05, split=None, step=0, **kw):
        kw.setdefault("measuring", True)
        kw.setdefault("interface", 0)
        super().__init__(**kw)
        self.hz = hz
        self.next_at = time.monotonic() + first_s
        self.split_n = split
        self.step = step
        self.ts = 1 << 30
        self._parts = []

    def _next_frame(self):
        if not self.step:
            return CHUNK
        frame = pb_frame([100], ts=self.ts)
        self.ts += self.step
        return frame

    @property
    def in_waiting(self):
        now = time.monotonic()
        while self.measuring and self.next_at <= now:
            frame = self._next_frame()
            if self.split_n:
                self._rx += frame[:self.split_n]
                self._parts.append([self.next_at + 0.05,
                                    frame[self.split_n:]])
            else:
                self._rx += frame
            self.next_at += 1.0 / self.hz
        for item in list(self._parts):
            if item[0] <= now:
                self._rx += item[1]
                self._parts.remove(item)
        return _Board.in_waiting.fget(self)


@pytest.mark.parametrize("hz", [1, 3])
def test_r6_a_slow_stream_takes_the_query_path_and_is_stopped(
        monkeypatch, hz):
    """Gaps longer than the quiet window: the bytes heard are discarded,
    the state is read with two agreeing clean windows (bytes were heard),
    and the stream to this port is stopped."""
    board = _SlowStream(hz, reply_delay_polls=2)
    dev, _ = _connect(monkeypatch, board)
    assert board.written[:2] == [COND, COND]
    assert board.written.index(IFACE) < board.written.index(STOP)
    assert dev._comm.session_bytes_at_open > 0
    assert dev.session_stopped_at_connect is True
    assert dev.session_condition == 0
    assert board.measuring is False


def test_r6_a_10_hz_stream_pours_and_is_stopped_first(monkeypatch):
    """No 0.3 s gap for 1.5 s: pouring, so STOP is the first write."""
    board = _SlowStream(10)
    iface = _open(monkeypatch, board)
    assert board.written[0] == STOP
    assert iface.session_stopped_at_open is True
    assert iface.session_condition_at_open == 0


@pytest.mark.parametrize("kw, cond", [(dict(), 0),
                                      (dict(sd_logging=True), 1024)],
                         ids=["idle", "sd-only"])
def test_r6_stale_leftovers_then_silence_are_not_a_stream(
        monkeypatch, kw, cond):
    """Leftovers trickling in over 0.2 s, then silence: not a stream, so no
    STOP; the state is read with two agreeing clean windows."""
    board = _Board(**kw)
    t0 = time.monotonic()
    board._timed = [[t0, CHUNK], [t0 + 0.1, CHUNK], [t0 + 0.2, CHUNK]]
    iface = _open(monkeypatch, board)
    assert STOP not in board.written
    assert board.written[:2] == [COND, COND]
    assert iface.session_bytes_at_open == 3 * len(CHUNK)
    assert iface.session_condition_at_open == cond


@pytest.mark.parametrize("late_s", [1.25, 1.55],
                         ids=["auditor", "into-the-confirm-window"])
def test_r6_f0_a_late_reply_never_confirms_an_ignored_stop(
        monkeypatch, late_s):
    """r5 #0: a measuring WiFi board ignores STOP; the interface reply
    comes after its read timed out, and the condition reply after STOP is
    300 ms late. The late `1` is drained, or, landing in the confirming
    window, needs a second clean read to agree: it never reads as idle."""
    board = _Board(measuring=True, interface=1, stop_works=False,
                   timed={IFACE.strip(): [late_s], COND.strip(): [0, 0.3]})
    iface = _open(monkeypatch, board, stop_running=True)
    assert STOP in board.written
    assert iface.session_condition_at_open == 16
    assert iface.session_active_at_open is True
    assert iface.session_stopped_at_open is False


def test_r6_f1_a_cut_frame_whose_length_byte_is_lf_is_never_read(
        monkeypatch):
    """r5 #1, impossible by construction: nothing heard unasked is parsed,
    and a window holding any frame byte is noisy. The auditor's 2 Hz
    one-channel stream, each frame cut after its first 5 bytes."""
    assert pb_frame([100], ts=1 << 30) == bytes.fromhex(
        "0a0880808080041202c801")
    board = _SlowStream(2, split=5, step=21_000_000, reply_delay_polls=2)
    dev, _ = _connect(monkeypatch, board)
    assert dev._device_info["idn"] == IDN_LINE
    assert dev.session_stopped_at_connect is True
    assert dev.session_condition == 0


@pytest.mark.parametrize("kw, cond", [(dict(sd_logging=True), 1024),
                                      (dict(), 0)], ids=["sd-only", "idle"])
def test_r6_f2_one_stray_byte_does_not_discard_every_reply(
        monkeypatch, kw, cond):
    """r5 #2: one stray byte on a board that sends no frames."""
    board = _Board(**kw)
    board.late_once = b"\x00\r\n"
    dev, _ = _connect(monkeypatch, board)
    assert STOP not in board.written
    assert dev.session_condition == cond
    assert dev._device_info["idn"] == IDN_LINE


F3_ROW = b"42000000,1.25,42000000,3.50\r\n"


def test_r6_f3_measuring_with_the_interface_unknown_is_treated_as_pouring(
        monkeypatch):
    """r5 #3: firmware refuses INTerface? while measuring. The port may
    still be poured into, so the identity comes from clean windows only
    (never the CSV row), and the echo setter and metadata are skipped."""
    board = _CondButNoInterface(measuring=True, interface=0,
                                idn_delay_polls=30,
                                once_after={b"*IDN?": F3_ROW})
    dev, calls = _connect(monkeypatch, board, stop_running=False)
    assert dev._device_info["idn"] == IDN_LINE
    assert dev._comm.session_stream_pouring_at_open is True
    assert ECHO not in board.written
    assert calls == []


def test_r6_f3_a_row_before_every_identity_reply_raises_never_taken(
        monkeypatch):
    """The auditor's board: the row lands before EVERY *IDN? reply. No
    window is clean, so connect raises rather than take the row."""
    board = _CondButNoInterface(measuring=True, interface=0,
                                idn_delay_polls=30,
                                packet_after={b"*IDN?": F3_ROW})
    monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: board)
    monkeypatch.setattr(NyquistDevice, "refresh_metadata",
                        lambda self, timeout=2.0: None)
    with pytest.raises(DAQiFiConnectionError, match="identity"):
        NyquistDevice.connect("FAKEPORT", stop_running=False)
    assert ECHO not in board.written
    assert board.is_open is False


def test_r6_f3_the_plain_path_takes_only_a_whole_identity_line(monkeypatch):
    """r5 #3 on a quiet port: `DAQiFi,Nq1` (one field) before the reply is
    not the identity."""
    board = _Board(packet_after={b"*IDN?": b"DAQiFi,Nq1\r\n"})
    dev, _ = _connect(monkeypatch, board)
    assert dev._device_info["idn"] == IDN_LINE


@pytest.mark.parametrize("source", ["echo", "metadata"])
def test_r6_f4_a_midsession_refusal_is_popped_before_the_next_setter(
        monkeypatch, source):
    """r5 #4: firmware between fw#1353 and fw#1635 refuses the echo setter
    (or the metadata query) during a session and queues -221. It is popped
    at connect, so power_up()'s SYSTem:ERRor? after stop_session() reads
    only its own result."""
    board = _Board(sd_logging=True, refuses_midsession=(source == "echo"))
    monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: board)

    def metadata(self, timeout=2.0):
        if source == "metadata" and board.sd_logging:
            board.refused.append((b"SYSInfoPB?", -221))
            board.errq.append(-221)
    monkeypatch.setattr(NyquistDevice, "refresh_metadata", metadata)
    dev = NyquistDevice.connect("FAKEPORT")
    assert dev.session_active is True
    assert board.refused                  # the refusal really was queued
    dev.stop_session()
    dev.power_up()                        # must not raise CommandError
    assert board.errq == []


def test_r6_stop_session_on_a_port_that_keeps_pouring_raises(monkeypatch):
    """stop_session(): the port never goes quiet after STOP, so the stop is
    not confirmed and nothing after it is parsed."""
    board = _Board(measuring=True, interface=0, stop_works=False)
    dev, _ = _connect(monkeypatch, board, stop_running=False)
    board.usb_stream = True               # it pours from now on
    board.written.clear()
    with pytest.raises(CommandError, match="did not stop"):
        dev.stop_session()
    assert board.written == [STOP]
    assert dev.session_active is True


@pytest.mark.parametrize("line, want", [
    ("DAQiFi,Nq1,7E00,3.10.0", "DAQiFi,Nq1,7E00,3.10.0"),
    ("daqifi> DAQIFI,Nq3,1,2,extra", "DAQIFI,Nq3,1,2,extra"),
    ("DAQiFi,Nq1,0", None),                  # three fields
    ("DAQiFi,Nq1, ,01-02", None),            # a blank field
    ("XDAQiFi,Nq1,0,01-02", None),
    ("DAQiFi,Nq1,0,01\x0802", None),         # a non-printable byte
    ("42000000,1.25,42000000,3.50", None),
])
def test_r6_identity_line(line, want):
    assert identity_line(line) == want


def test_r6_an_error_queue_reply_window():
    assert classify_reply_window(b'SYSTem:ERRor?\r\n0,"No error"\r\n',
                                 "SYSTem:ERRor?", REPLY_ERRQ) == (
        "clean", '0,"No error"')
    assert classify_reply_window(b'16\r\n0,"No error"\r\n',
                                 "SYSTem:ERRor?", REPLY_ERRQ) == (
        "noisy", None)


def test_r6_a_junk_byte_before_an_error_word_is_noisy_not_a_refusal():
    """A non-text byte makes its line noisy even when what follows reads
    as a reply once stripped (str.lstrip() drops \\x1c)."""
    for junk in (b"\x1cERROR\r\n16\r\n", b"\x1c**ERROR: -113\r\n"):
        assert classify_reply_window(junk, Q, REPLY_INT) == ("noisy", None)


# ================== r7: one outstanding query, unasked bytes, error pops

def test_r7_f0_a_retried_stop_session_never_takes_a_late_reply(monkeypatch):
    """r6 #0: the first stop_session() leaves its interface query
    unanswered; the second must not take that late `1` as its condition.
    The query stays outstanding on the instance, and nothing is asked until
    its line arrives."""
    board = _Board(measuring=True, interface=1, stop_works=False)
    dev, _ = _connect(monkeypatch, board)
    board.timed = {IFACE.strip(): [1.55], COND.strip(): [0, 0.3]}
    for _ in range(2):
        with pytest.raises(CommandError, match="still reports a session"):
            dev.stop_session()
        assert dev.session_active is True
        assert dev.session_condition == 16


def test_r7_f1_two_delayed_replies_never_confirm_a_stop(monkeypatch):
    """r6 #1: interface replies 4.4/3.3/2.2 s late. At most one query is
    outstanding, so no second late reply exists to agree with the first."""
    board = _Board(measuring=True, interface=1, stop_works=False,
                   timed={IFACE.strip(): [4.4, 3.3, 2.2],
                          COND.strip(): [0, 0, 0.55, 0.55]})
    board.late_once = CHUNK
    iface = _open(monkeypatch, board, stop_running=True)
    assert STOP in board.written
    assert iface.session_stopped_at_open is False
    assert iface.session_active_at_open is not False
    assert board.measuring is True


class _TailAfterReply(_Board):
    """Each condition reply is followed, in the same read, by a frame cut
    two bytes short; the two bytes (`1\\n`) arrive 115 ms after the query.
    The interface reply is 50 ms late."""

    FRAME = pb_frame([3192, 5])

    def _handle(self, line):
        if line == COND.strip():
            self._line = line
            self._rx += b"%d\r\n" % (16 if self.measuring else 0)
            self._rx += self.FRAME[:-2]
            self._timed.append([time.monotonic() + 0.115, self.FRAME[-2:]])
            return
        super()._handle(line)


def test_r7_f2_a_frame_tail_after_a_clean_reply_is_never_the_interface(
        monkeypatch):
    """r6 #2: bytes after the reply line in the same read count as heard,
    so the interface needs two agreeing clean reads."""
    assert _TailAfterReply.FRAME[-2:] == b"1\n"
    board = _TailAfterReply(measuring=True, interface=0,
                            timed={IFACE.strip(): [0.05] * 6})
    dev, calls = _connect(monkeypatch, board)
    assert STOP in board.written
    assert dev.session_stopped_at_connect is True
    assert calls == [2.0]


def test_r7_f3_a_byte_in_the_last_pre_query_sleep_is_not_the_reply(
        monkeypatch):
    """r6 #3: a leftover `1` arriving 398 ms after verify, inside the last
    sleep of the pre-query silence: the port is polled again before the
    write, so it is drained, never read as the condition."""
    board = _Board(sd_logging=True, reply_delay_polls=3)

    def verify(port):
        port._timed.append([time.monotonic() + 0.398, b"1\r\n"])
        return True
    monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: board)
    iface = SerialInterface("FAKEPORT")
    iface.verify = verify
    iface.probe_session = True
    assert iface.open() is True
    assert iface.session_condition_at_open == 1024
    assert iface.session_active_at_open is True
    assert board.sd_logging is True


def test_r7_f4_a_stream_that_pours_after_an_ignored_stop_raises(monkeypatch):
    """r6 #4: quiet at first (the 5 Hz stream starts at 0.7 s), USB, so
    STOP; it is ignored and the port never goes quiet: connect raises
    instead of returning on a stream still running."""
    board = _SlowStream(5, first_s=0.7, stop_works=False)
    monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: board)
    with pytest.raises(DAQiFiConnectionError, match="did not stop"):
        NyquistDevice.connect("FAKEPORT")
    assert STOP in board.written
    assert board.is_open is False


def test_r7_f5_an_unterminated_identity_fragment_is_not_the_identity(
        monkeypatch):
    """r6 #5: the *IDN? reply is cut after `01-`; only a line whose
    terminator arrived counts, so the version is 01-02, not 01-."""
    board = _Board(split=(25, 20))
    dev, _ = _connect(monkeypatch, board)
    assert dev._device_info["idn"] == IDN_LINE
    assert dev.firmware_version == "01-02"


def test_r7_f6_a_timed_out_refused_probe_leaves_no_error(monkeypatch):
    """r6 #6: the condition probe's error reply comes after its read timed
    out. Its -113 is popped at the end of connect."""
    board = _Board(answers_cond="error", timed={COND.strip(): [1.06]})
    dev, _ = _connect(monkeypatch, board)
    assert board.errq == []
    dev.power_up()                        # must not raise CommandError


def test_r7_f6_a_refused_setter_after_a_timed_out_probe_is_popped(
        monkeypatch):
    """r6 #6: the probe timed out, so the session is unknown, and the echo
    setter went to a recording board that refuses it (-221): popped at the
    end of connect, and stop_session() still confirms its stop."""
    board = _Board(sd_logging=True, refuses_midsession=True,
                   timed={COND.strip(): [1.06]})
    dev, _ = _connect(monkeypatch, board)
    assert board.refused
    dev.stop_session()
    assert dev.session_active is False
    dev.power_up()
    assert board.errq == []


def test_r7_f6_a_stale_error_heard_on_an_idle_board_is_popped(monkeypatch):
    """An error marker heard unasked on a board read as idle: an error may
    be queued, so it is popped."""
    board = _Board()
    board.errq.append(-113)
    board.late_once = b"**ERROR: -113, Undefined header\r\n"
    dev, _ = _connect(monkeypatch, board)
    assert dev.session_active is False
    assert board.errq == []


def test_r7_f7_a_printable_frame_tail_does_not_hide_an_error(monkeypatch):
    """r6 #7: the frame before the error reply ends in `5`, so the run
    reads `5**ERROR: ...`; the marker is found anywhere in it and the
    queue is popped."""
    board = _Board(answers_cond="error",
                   packet_after={COND.strip(): pb_frame([3400])})
    assert pb_frame([3400])[-1:] == b"5"
    dev, _ = _connect(monkeypatch, board)
    assert board.errq == []
    dev.power_up()


def test_r7_a_reply_never_received_blocks_every_later_query(monkeypatch):
    """At most one outstanding query: the condition reply never comes, so
    nothing else is asked; the state is unreadable, and a stop is not
    confirmed."""
    board = _Board(sd_logging=True, timed={COND.strip(): [60, 60, 60]})
    board.late_once = CHUNK               # heard: a timeout is retried
    iface = _open(monkeypatch, board)
    assert board.written == [COND]        # bytes heard, state unknown
    assert iface.session_condition_at_open is None
    board.written.clear()
    assert iface.stop_running_session() is None
    assert board.written == [STOP]


def test_r7_f6_an_error_left_before_a_timed_out_probe_is_popped(monkeypatch):
    """A probe query timed out (its late reply is a value, the board is
    idle): an error may be queued, so the queue is popped anyway."""
    board = _Board(timed={COND.strip(): [1.06]})
    board.late_once = CHUNK               # heard: the timeout is retried
    board.errq.append(-200)
    dev, _ = _connect(monkeypatch, board)
    assert dev.session_active is False
    assert board.errq == []


def test_r7_f6_a_setter_refused_by_a_board_of_unknown_state_is_popped(
        monkeypatch):
    """Older firmware refuses the condition query (popped at once), so the
    session is unknown; the echo setter it then gets is refused too (-221):
    popped before connect returns."""
    board = _Board(sd_logging=True, refuses_midsession=True,
                   answers_cond="error")
    dev, _ = _connect(monkeypatch, board)
    assert dev.session_active is None
    assert board.refused
    assert board.errq == []
