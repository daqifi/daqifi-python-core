"""#299: connecting to a board that is already running a session.

A script that dies mid-stream leaves the board streaming. Firmware v3.10.0
then refuses setup commands (-221) until the stream stops, so the next
connect() used to fail or come up half-configured. The policy (coordinator
decision B):

- connect() listens SILENTLY first. The firmware writes nothing to USB
  unasked and streams at 1 Hz or faster, so bytes that come back after a
  gap (or never pause) are a stream pouring into THIS port: it is stopped
  (None/True) or the open is refused (False). What is heard is never
  parsed. A stop is confirmed only after 2.5 s of silence (r8);
- a query is written only to a port proven silent (1.2 s with nothing
  heard, 2.5 s after a leftover), so any byte in its window but the echo,
  a prompt or the reply is an anomaly: UNKNOWN, never parsed (r8). A USB
  stream to this port (bit 4 with SYSTem:STReam:INTerface? at USB or
  USB+SD) is stopped; an UNKNOWN state is stopped only by
  stop_running=True;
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
                                   REPLY_STATE, SESSION_STATE_QUERY,
                                   SerialInterface, classify_reply_window,
                                   identity_line, parse_oper_condition)
from daqifi._internal.proto.DaqifiOutMessage_pb2 import DaqifiOutMessage
from daqifi.device import NyquistDevice
from daqifi.exceptions import CommandError
from daqifi.exceptions import ConnectionError as DAQiFiConnectionError
from daqifi.exceptions import StreamRunningError

STOP = b"SYSTem:STReam:STOP\r\n"
COND = b"*IDN?;:STATus:OPERation:CONDition?\r\n"
IFACE = b"SYSTem:STReam:INTerface?\r\n"
ECHO = b"SYSTem:ECHO -1\r\n"
ERRQ = b"SYSTem:ERRor?\r\n"
IDN = b"*IDN?\r\n"
IDN_LINE = "DAQiFi,Nq1,0123456789ABCDEF,01-02"
#: The plain condition query, which the firmware answers too (a bare int).
PLAIN_COND = b"STATus:OPERation:CONDition?\r\n"


def state_reply(cond, idn=IDN_LINE):
    """The board's reply to COND (#299 r10): its identity and condition on
    one CRLF line, no space after the ';' (the shape read on hardware)."""
    return b"%s;%d\r\n" % (idn.encode(), cond)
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


def codes_for_bytes(data):
    """sint32 codes whose zigzag varints are exactly ``data`` (each byte
    below 0x80 is a one-byte varint), so a frame's packed field 2 holds
    those bytes verbatim."""
    assert all(b < 0x80 for b in data)
    return [b // 2 if b % 2 == 0 else -(b + 1) // 2 for b in data]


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
        elif line in (COND.strip(), PLAIN_COND.strip()):
            if self.answers_cond in ("error", "error2"):
                self._unknown()
            elif self.answers_cond:
                cond = (16 if self.measuring else 0) | (
                    1024 if self.sd_logging else 0)
                self._later(state_reply(cond) if line == COND.strip()
                            else b"%d\r\n" % cond)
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

def test_a_usb_stream_pouring_in_is_stopped_by_true_before_any_query(
        monkeypatch):
    """r6: bytes that keep arriving while nothing was sent are a stream to
    this port. With stop_running=True, STOP is the first write; the port
    must stay silent 2.5 s, and only then is the state read. Bytes heard
    may have queued an error, so the queue is popped (r8)."""
    board = _Board(usb_stream=True)
    iface = _open(monkeypatch, board, stop_running=True)
    assert board.written == [STOP, COND, ERRQ, ECHO]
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
def test_a_quiet_usb_stream_is_reported_not_stopped(monkeypatch, interface):
    """Review M2, r9: nothing arrives, but the board measures with a USB
    interface. The default never stops it: it is reported, and a stream
    that may reach this port skips the echo setter."""
    board = _Board(measuring=True, interface=interface)
    iface = _open(monkeypatch, board)
    assert board.written == [COND, IFACE]
    assert board.measuring is True
    assert iface.session_stopped_at_open is False
    assert iface.session_active_at_open is True
    assert iface.session_stream_pouring_at_open is True


@pytest.mark.parametrize("interface", [0, 3])
def test_a_quiet_usb_stream_is_stopped_by_true(monkeypatch, interface):
    board = _Board(measuring=True, interface=interface)
    iface = _open(monkeypatch, board, stop_running=True)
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
    before the reply on a proven port: an anomaly, so nothing is parsed and
    the state is UNKNOWN (r8): it never STOPs by default, and the setup
    that would write into the stream is skipped."""
    noise = pb_frame(codes_for_bytes(b"\r\n1040\r\n"))
    board = _Board(measuring=True, interface=1,
                   packet_after={COND.strip(): noise, IFACE.strip(): noise})
    iface = _open(monkeypatch, board)
    assert STOP not in board.written
    assert set(board.written) == {COND, ERRQ}   # the anomaly may have queued
    assert iface.session_condition_at_open is None
    assert iface.session_streaming_here_at_open is None
    assert iface.session_stream_pouring_at_open is True
    assert iface.echo_disable_skipped is True


def test_an_unknown_state_is_stopped_by_an_explicit_true(monkeypatch):
    """A frame inside the condition window: the state is unknown, and the
    condition reply owed behind it can no longer be told apart. True still
    sends the stop, but cannot confirm it on this connection, so connect()
    raises (r9: loud); a new connect(stop_running=True) confirms it."""
    board = _Board(measuring=True, interface=1, once_after={
        COND.strip(): pb_frame(codes_for_bytes(b"\r\n1040\r\n"))})
    monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: board)
    with pytest.raises(DAQiFiConnectionError, match="not confirmed"):
        NyquistDevice.connect("FAKEPORT", stop_running=True)
    assert STOP in board.written
    assert board.measuring is False
    board.is_open = True
    dev, _ = _connect(monkeypatch, board, stop_running=True)
    assert dev.session_active is False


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


def test_an_ignored_stop_on_a_quiet_port_raises(monkeypatch):
    """r9: an SD recording that ignores STOP. The port goes quiet, but the
    condition still shows the recording: stop_running=True raises, loudly,
    with the port released."""
    board = _Board(sd_logging=True, stop_works=False)
    monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: board)
    with pytest.raises(DAQiFiConnectionError,
                       match="still reports a session") as info:
        NyquistDevice.connect("FAKEPORT", stop_running=True)
    assert info.value.session_condition == 1024
    assert board.written == [COND, STOP, COND]
    assert board.sd_logging is True
    assert board.is_open is False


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
    """`rx`: bytes already received when verify returns. `late`: bytes
    still in flight, arriving 0.1 s later by the clock: after open()'s
    reset (microseconds later), inside its 1.2 s listen. By the clock and
    not "at the next poll", because open() itself polls in_waiting before
    the reset (r10 #5), and a real port's bytes do not arrive because it
    is polled."""
    def verify(port):
        port.write(b"*IDN?\r\n")
        port.readline()               # reads the reply, not the prompt
        port._rx += rx
        if late:
            port._timed.append([time.monotonic() + 0.1, late])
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


@pytest.mark.parametrize("stop_running", [None, False])
def test_connect_never_stops_a_pouring_stream_on_its_own(monkeypatch,
                                                         stop_running):
    """r9 (operator policy): a stream pouring into the port makes connect()
    raise StreamRunningError, typed and saying how to stop it, before the
    library writes a single byte. The stream keeps running."""
    board = _Board(usb_stream=True)
    monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: board)
    with pytest.raises(StreamRunningError,
                       match="a stream is running on FAKEPORT; pass "
                             "stop_running=True to stop it") as info:
        NyquistDevice.connect("FAKEPORT", stop_running=stop_running)
    assert isinstance(info.value, DAQiFiConnectionError)
    assert info.value.session_stream_pouring is True
    assert info.value.session_condition is None
    assert board.written == []
    assert board.usb_stream is True
    assert board.is_open is False


def test_connect_stops_a_usb_stream_only_when_told_to(monkeypatch):
    board = _Board(usb_stream=True)
    dev, calls = _connect(monkeypatch, board, stop_running=True)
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


#: Bytes that land before the *IDN? reply and must never be the identity.
IDN_DECOYS = {
    "csv": b"12.500,1.25,3.50\r\n",
    "frame-daqifi": bytes.fromhex(
        "1908c6ecd8e30412084441516946692c0a2a020000aa0202ffff"),
    "frame-digits-identity": pb_frame(codes_for_bytes(
        b"\r\n1040\r\nDAQiFi,Nq9,EVIL,99-99\r\n7\r\n")),
    "binary-identity": b"\x12\x05\r\nDAQiFi,Nq9,EVIL,99-99\r\n",
    "short": b"DAQiFi,partial\r\n",
    "blank": b"DAQiFi,Nq1,,01-02\r\n",
    "invalid-frame": pb_frame(codes_for_bytes(b"DAQiFi,Nq9,EVIL,99\r\n"),
                              raw_tail=b"\x0d\x00\x00\x00\x00"),
}


@pytest.mark.parametrize("decoy", list(IDN_DECOYS), ids=list(IDN_DECOYS))
def test_a_decoy_is_never_taken_for_the_identity(monkeypatch, decoy):
    """Re-gate #5, r3 #6, r5: with a slow stream kept on this port, bytes
    land before the *IDN? reply. On a proven port that is an anomaly: the
    identity is unreadable and connect raises, never taking the decoy."""
    board = _Board(measuring=True, interface=0, idn_delay_polls=20,
                   once_after={b"*IDN?": IDN_DECOYS[decoy]})
    monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: board)
    monkeypatch.setattr(NyquistDevice, "refresh_metadata",
                        lambda self, timeout=2.0: None)
    with pytest.raises(DAQiFiConnectionError, match="identity") as info:
        NyquistDevice.connect("FAKEPORT", stop_running=False)
    assert "stop_running=True" in str(info.value)
    assert info.value.session_stream_pouring is True
    assert board.measuring is True
    assert board.is_open is False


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
    """r3 #1: forms the library already supports are not stream bytes. A
    prompt after the reply line is not foreign, so the state is read."""
    board = _Board(sd_logging=True, **kw)
    iface = _open(monkeypatch, board)
    assert STOP not in board.written
    assert board.sd_logging is True
    if kw.get("answers_cond") == "error2":
        assert board.written.count(COND) == 1     # a refusal, at once
    else:
        assert iface.session_condition_at_open == 1024
        assert iface.session_active_at_open is True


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
    comes from a reply window, and nothing is set up."""
    board = _Board(measuring=True, interface=0, stop_works=False,
                   idn_delay_polls=30)
    dev, calls = _connect(monkeypatch, board)
    assert dev._device_info["idn"] == IDN_LINE
    assert dev.session_active is True
    assert ECHO not in board.written
    assert calls == []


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
def test_r4_connect_true_stops_a_real_usb_stream_at_any_rate(
        monkeypatch, rate, mask):
    """Round-4 finding: on real frames the old in-band parse took a frame's
    digit tail for candidates, the state read UNKNOWN, and the default
    stopped 3/5 at 20 kB/s down to 0/5 at 800 kB/s. r6: the silent listen
    finds the stream pouring in; with stop_running=True (r9: the only way
    connect stops anything) STOP is the first write (no reply is ever
    parsed during the stream), and it stops at every rate. Two seeds: what
    is heard is never parsed, so the frames' content no longer matters."""
    results = []
    for seed in range(2):
        board = _PacedBoard(rate, seed, usb_stream=True, mask=mask)
        dev, _ = _connect(monkeypatch, board, stop_running=True)
        results.append((board.written[0] == STOP,
                        dev._comm.session_streaming_here_at_open,
                        dev.session_stopped_at_connect,
                        dev.session_condition))
        dev._comm.close()
    assert results == [(True, False, True, 0)] * 2, results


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
    dev, _ = _connect(monkeypatch, board, stop_running=True)
    assert STOP in board.written
    assert dev._comm.session_streaming_here_at_open is False
    assert dev.session_stopped_at_connect is True
    assert dev.session_condition == 0
    assert dev.session_active is False


@pytest.mark.parametrize("code", TAIL_CODES)
def test_r6_a_pouring_usb_plus_sd_session_is_stopped_recording_and_all(
        monkeypatch, code):
    """r6 (a residual until r9): a USB+SD session whose host went away
    pours into the port; stop_running=True ends its SD recording too, and
    only when asked (the default raises, see below)."""
    frame = pb_frame([1200, 1500, 1600, 1700, 1800, 1900, 2000, code])
    board = _Board(usb_stream=True, sd_logging=True, interface=3,
                   chunk=frame, chunk_every=3, reply_delay_polls=3)
    iface = _open(monkeypatch, board, stop_running=True)
    assert board.written[0] == STOP
    assert board.sd_logging is False
    assert iface.session_stopped_at_open is True
    assert iface.session_condition_at_open == 0


def test_r6_an_ignored_stop_on_a_pouring_port_is_not_confirmed(monkeypatch):
    """r6: confirming a stop needs the port to go quiet. A board that
    ignores STOP keeps pouring frames ending in '5'; nothing after the STOP
    is parsed, and connect(stop_running=True) raises with the port
    released."""
    frame = pb_frame([1200, 1500, 1600, 1700, 1800, 1900, 2000, 3400])
    board = _Board(usb_stream=True, chunk=frame, stop_works=False)
    monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: board)
    with pytest.raises(DAQiFiConnectionError, match="did not stop") as info:
        NyquistDevice.connect("FAKEPORT", stop_running=True)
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


def test_r5_digits_and_daqifi_inside_a_frame_are_never_a_reply():
    """A frame whose packed samples spell a digit line and a whole identity
    line lands before a reply: neither is read."""
    inside = b"\r\n1040\r\nDAQiFi,Nq9,EVIL,99-99\r\n7\r\n"
    frame = pb_frame(codes_for_bytes(inside))
    assert classify_reply_window(frame + b"16\r\n", Q, REPLY_INT) == (
        "noisy", None)
    assert classify_reply_window(frame + IDN_LINE.encode() + b"\r\n",
                                 "*IDN?", REPLY_IDN) == ("noisy", None)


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
    dev, _ = _connect(monkeypatch, board, stop_running=True)
    assert STOP in board.written
    assert dev.session_stopped_at_connect is True
    assert dev.session_condition == 0


@pytest.mark.parametrize("answers", ["error", "error2"],
                         ids=["ERROR", "plain-ERROR"])
def test_r5_a_refused_probe_on_a_noisy_port_leaves_no_error(
        monkeypatch, answers):
    """A frame lands before the refusal on a proven port: an anomaly, so
    the state is UNKNOWN, and anything it may have queued is popped once
    the port is proven silent again (r8)."""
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
    """If the state cannot be read (older firmware answers the condition
    query with an error), session_active is None (unknown), never False,
    and nothing is stopped."""
    board = _Board(sd_logging=True, answers_cond="error")
    dev, _ = _connect(monkeypatch, board)
    assert STOP not in board.written
    assert dev.session_condition is None
    assert dev.session_active is None
    assert dev.session_stopped_at_connect is False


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
    dev, _ = _connect(monkeypatch, board, stop_running=True)        # must not raise
    assert board.written[0] == STOP              # nothing parsed before
    assert dev._comm.session_streaming_here_at_open is False
    assert dev.session_stopped_at_connect is True
    assert dev.session_condition == 0
    assert dev.session_active is False
    assert board.usb_stream is False


def test_r5_an_unreadable_port_raises_with_what_it_found(monkeypatch):
    """A quiet port whose state and identity are unreadable: connect()
    raises and carries what it found. The port was proven silent, so no
    stream is reported as reaching it (r8), and nothing was stopped."""
    board = _Board(sd_logging=True, answers_cond=False,
                   idn_delay_polls=10 ** 9)
    monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: board)
    monkeypatch.setattr(NyquistDevice, "refresh_metadata",
                        lambda self, timeout=2.0: None)
    with pytest.raises(DAQiFiConnectionError) as info:
        NyquistDevice.connect("FAKEPORT")
    err = info.value
    assert STOP not in board.written
    assert err.session_stream_pouring is False
    assert err.session_condition is None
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
    dev, _ = _connect(monkeypatch, board, stop_running=True)
    assert STOP in board.written
    assert dev._comm.session_streaming_here_at_open is False
    assert dev.session_condition == 0


def test_r6_a_stale_value_before_the_reply_is_never_read(monkeypatch):
    """A stale `0` arriving just after the listen ends lands in the first
    window ahead of the (slower) reply. The reply right behind it makes the
    window an anomaly (r8): UNKNOWN, never 0."""
    board = _Board(sd_logging=True, reply_delay_polls=10)
    listen = SerialInterface._listen

    def listen_then_leftover(self):
        found = listen(self)
        board._timed.append([time.monotonic() + 0.02, b"0\r\n"])
        return found
    monkeypatch.setattr(SerialInterface, "_listen", listen_then_leftover)
    iface = _open(monkeypatch, board)
    assert iface.session_condition_at_open is None
    assert iface.session_active_at_open is None
    assert STOP not in board.written


def test_r5_a_reply_at_the_end_of_the_bytes_is_not_waited_past(monkeypatch):
    """A whole reply line ends the window at once, not at the 1 s cap."""
    board = _Board(sd_logging=True)
    iface = _open(monkeypatch, board)
    start = time.monotonic()
    value, _ = iface._read_state(Q, 0xFFFF)
    assert value == 1024
    assert time.monotonic() - start < 0.6    # the 0.1 s tail, not the cap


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


def test_r6_a_10_hz_stream_pours_and_is_stopped_first(monkeypatch):
    """No 0.3 s gap for 1.5 s: pouring, so STOP is the first write."""
    board = _SlowStream(10)
    iface = _open(monkeypatch, board, stop_running=True)
    assert board.written[0] == STOP
    assert iface.session_stopped_at_open is True
    assert iface.session_condition_at_open == 0


@pytest.mark.parametrize("late_s", [1.25, 1.55],
                         ids=["auditor", "into-the-confirm-window"])
def test_r6_f0_a_late_reply_never_confirms_an_ignored_stop(
        monkeypatch, late_s):
    """r5 #0: a measuring WiFi board ignores STOP; the interface reply
    comes after its read timed out, and the condition reply after STOP is
    300 ms late. The late `1` is matched as the owed reply, never read as a
    condition: it never reads as idle, and the unconfirmed stop raises."""
    board = _Board(measuring=True, interface=1, stop_works=False,
                   timed={IFACE.strip(): [late_s], COND.strip(): [0, 0.3]})
    monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: board)
    with pytest.raises(DAQiFiConnectionError,
                       match="still reports a session") as info:
        NyquistDevice.connect("FAKEPORT", stop_running=True)
    assert STOP in board.written
    assert info.value.session_condition == 16
    assert board.measuring is True


def test_r6_f1_a_cut_frame_whose_length_byte_is_lf_is_never_read(
        monkeypatch):
    """r5 #1, impossible by construction: nothing heard unasked is parsed.
    The auditor's 2 Hz one-channel stream, each frame cut after its first
    5 bytes: it pours, and is stopped before any query."""
    assert pb_frame([100], ts=1 << 30) == bytes.fromhex(
        "0a0880808080041202c801")
    board = _SlowStream(2, split=5, step=21_000_000, reply_delay_polls=2)
    dev, _ = _connect(monkeypatch, board, stop_running=True)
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
    still be poured into, so the identity comes from a reply window, and
    the echo setter and metadata are skipped."""
    board = _CondButNoInterface(measuring=True, interface=0,
                                idn_delay_polls=30)
    dev, calls = _connect(monkeypatch, board, stop_running=False)
    assert dev._device_info["idn"] == IDN_LINE
    assert dev._comm.session_stream_pouring_at_open is True
    assert ECHO not in board.written
    assert calls == []


def test_r6_f3_a_row_before_every_identity_reply_raises_never_taken(
        monkeypatch):
    """The auditor's board: the row lands before EVERY *IDN? reply, an
    anomaly: connect raises rather than take the row."""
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
    """r6 #0: an interface reply comes after its read timed out; it is
    matched as the owed reply and never taken as a condition, here or in
    the retried stop_session()."""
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
    monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: board)
    with pytest.raises(DAQiFiConnectionError) as info:
        NyquistDevice.connect("FAKEPORT", stop_running=True)
    assert STOP in board.written
    assert info.value.session_condition in (None, 16)
    assert board.measuring is True


class _TailAfterReply(_Board):
    """Each condition reply is followed, in the same read, by a frame cut
    two bytes short; the two bytes (`1\\n`) arrive 115 ms after the query.
    The interface reply is 50 ms late."""

    FRAME = pb_frame([3192, 5])

    def _handle(self, line):
        if line == COND.strip():
            self._line = line
            self._rx += state_reply(16 if self.measuring else 0)
            self._rx += self.FRAME[:-2]
            self._timed.append([time.monotonic() + 0.115, self.FRAME[-2:]])
            return
        super()._handle(line)


def test_r7_f3_a_byte_in_the_last_pre_query_sleep_is_not_the_reply(
        monkeypatch):
    """r6 #3: a leftover `1` arriving 398 ms after verify lands in the
    listen: heard, then 2.5 s of silence, never read as the condition."""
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
    """r6 #4: the 5 Hz stream starts at 0.7 s, inside the listen, so it
    pours; STOP is ignored and the port never goes quiet: connect raises
    instead of returning on a stream still running."""
    board = _SlowStream(5, first_s=0.7, stop_works=False)
    monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: board)
    with pytest.raises(DAQiFiConnectionError, match="did not stop"):
        NyquistDevice.connect("FAKEPORT", stop_running=True)
    assert STOP in board.written
    assert board.is_open is False


def test_r7_f5_an_unterminated_identity_fragment_is_not_the_identity(
        monkeypatch):
    """r6 #5: the *IDN? reply is cut after `01-`; only a line whose
    terminator arrived counts, so the version is 01-02, not 01-."""
    board = _Board(split=(31, 20))       # after `01-`
    dev, _ = _connect(monkeypatch, board)
    assert dev._device_info["idn"] == IDN_LINE
    assert dev.firmware_version == "01-02"


def test_r7_f6_a_timed_out_refused_probe_leaves_no_error(monkeypatch):
    """r6 #6: the condition probe's error reply comes after its read timed
    out; matched as the owed reply, its -113 is popped (r7 #3)."""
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
    """Bytes heard unasked (here an error line) on a board read as idle: an
    error may be queued, so it is popped."""
    board = _Board()
    board.errq.append(-113)
    board.late_once = b"**ERROR: -113, Undefined header\r\n"
    dev, _ = _connect(monkeypatch, board)
    assert dev.session_active is False
    assert board.errq == []


def test_r7_f7_a_printable_frame_tail_does_not_hide_an_error(monkeypatch):
    """r6 #7: the frame before the error reply ends in `5`. On a proven
    port that is an anomaly: the state and the identity are unreadable, so
    connect raises, and the queue is popped first (r8)."""
    board = _Board(answers_cond="error",
                   packet_after={COND.strip(): pb_frame([3400])})
    assert pb_frame([3400])[-1:] == b"5"
    monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: board)
    with pytest.raises(DAQiFiConnectionError, match="identity"):
        NyquistDevice.connect("FAKEPORT")
    assert board.errq == []


def test_r7_a_reply_never_received_blocks_every_later_query(monkeypatch):
    """At most one outstanding query: the condition reply never comes, so
    nothing else is asked; the state is unreadable, and a stop is not
    confirmed."""
    board = _Board(sd_logging=True, timed={COND.strip(): [60, 60, 60]})
    board.late_once = CHUNK
    iface = _open(monkeypatch, board)
    # Owed, so no other query is asked; the port was proven silent, so the
    # echo setter goes out.
    assert board.written == [COND, ECHO]
    assert iface.session_condition_at_open is None
    board.written.clear()
    assert iface.stop_running_session() is None
    assert board.written == [STOP]


def test_r7_f6_an_error_left_before_a_timed_out_probe_is_popped(monkeypatch):
    """A probe query timed out (its late reply is a value, the board is
    idle): an error may be queued, so the queue is popped anyway."""
    board = _Board(timed={COND.strip(): [1.06]})
    board.late_once = CHUNK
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


# ======================= r8: queries only on a port proven silent (#299)
#
# The firmware writes nothing to USB unasked and streams at 1 Hz or faster
# (V), so a port silent for longer than a frame period carries no stream
# (I). A query is written only to such a port; nothing heard is parsed.

class _FrameStream(_SlowStream):
    """_SlowStream sending ``frame`` every time."""

    def __init__(self, hz, frame, **kw):
        super().__init__(hz, **kw)
        self.frame = frame

    def _next_frame(self):
        return self.frame


def test_r8_f0_a_frame_ending_in_1_lf_never_confirms_an_ignored_stop(
        monkeypatch):
    """r7 #0, the auditor's board: a 1 Hz stream of frames ending `1\\n`
    that ignores STOP, connected with stop_running=False, then two
    stop_session() calls with late replies. A 1 Hz stream now pours (its
    bytes come back after a gap), so stop_running=False refuses the open;
    the board is never read as idle."""
    frame = pb_frame([3192, 5])
    assert frame.endswith(b"1\n")
    board = _FrameStream(1, frame, stop_works=False)
    monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: board)
    monkeypatch.setattr(NyquistDevice, "refresh_metadata",
                        lambda self, timeout=2.0: None)
    refused = None
    try:
        dev = NyquistDevice.connect("FAKEPORT", stop_running=False)
    except DAQiFiConnectionError as exc:
        refused = exc
    else:
        board.next_at = time.monotonic() + 0.54
        board.timed = {IFACE.strip(): [0.20, 0.35, 0.65],
                       COND.strip(): [0, 0.30]}
        for _ in range(2):
            try:
                dev.stop_session()
            except CommandError:
                pass
            assert dev.session_active is not False   # it still measures
    assert board.measuring is True
    assert refused is not None and refused.session_stream_pouring is True
    assert STOP not in board.written


@pytest.mark.parametrize("stop_running", [None, True])
def test_r8_f1_a_printable_frame_tail_never_wedges_a_slow_stream(
        monkeypatch, stop_running):
    """r7 #1: a 1 Hz stream of one-channel frames ending in `'`, the
    first 0.53 s in. It pours, so it is never queried: the default raises
    with nothing written, and True stops it before any query."""
    frame = pb_frame([2500])
    assert frame[-1:] == b"'"
    board = _FrameStream(1, frame, first_s=0.53, reply_delay_polls=7)
    if stop_running is None:
        monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: board)
        with pytest.raises(StreamRunningError):
            NyquistDevice.connect("FAKEPORT")
        assert board.written == []
        return
    dev, _ = _connect(monkeypatch, board, stop_running=stop_running)
    assert board.written[0] == STOP
    assert board.measuring is False
    assert dev.session_stopped_at_connect is True
    assert dev.session_condition == 0


def test_r8_f2_a_reply_cut_by_the_cap_still_completes(monkeypatch):
    """r7 #2: `1024` arrives just before the 1 s cap and its CRLF 70 ms
    after. The cut reply is kept, so its line completes and the query is
    no longer owed: the state is read, and a stop confirmed."""
    board = _Board(sd_logging=True, split=(4, 1),
                   timed={COND.strip(): [0.98, 1.05]})
    dev, _ = _connect(monkeypatch, board)
    assert dev.session_condition == 1024
    assert dev.session_active is True
    dev.stop_session()
    assert dev.session_active is False
    assert board.sd_logging is False


def test_r8_f3_a_late_refusal_of_the_interface_query_is_popped(monkeypatch):
    """r7 #3: SYSTem:STReam:INTerface? times out and its **ERROR comes
    at 1.06 s, after the read. The late error is popped before connect
    returns, so power_up() after stop_session() reads only its own."""
    board = _CondButNoInterface(measuring=True, interface=0,
                                timed={IFACE.strip(): [1.06]})
    dev, _ = _connect(monkeypatch, board)
    dev.stop_session()
    dev.power_up()                        # must not raise CommandError
    assert board.errq == []


class _NumericRefusal(_SlowStream):
    """SYSTem:STReam:INTerface? is unknown: -113 is queued and the reply,
    in the numeric form, comes 0.4 s later, behind a frame."""

    def _handle(self, line):
        if line == IFACE.strip():
            self._line = line
            self.errq.append(-113)
            self._rx += CHUNK
            self._timed.append([time.monotonic() + 0.4,
                                b'-113,"Undefined header"\r\n'])
            return
        super()._handle(line)


def test_r8_f4_numeric_refusals_on_a_slow_stream_leave_no_error(
        monkeypatch):
    """r7 #4, the auditor's board: a 2 Hz stream from 0.8 s whose
    interface query is refused in the numeric form, a frame before each
    reply. It pours, so stop_running=True stops it first; no refusal is
    left queued."""
    board = _NumericRefusal(2, first_s=0.8)
    dev, _ = _connect(monkeypatch, board, stop_running=True)
    dev.stop_session()
    dev.power_up()                        # must not raise CommandError
    assert board.errq == []


def test_r8_f4_a_numeric_refusal_behind_a_frame_is_popped(monkeypatch):
    """r7 #4 with no stream to pour: the interface window holds a frame,
    an anomaly, and the numeric refusal comes later. What it queued is
    popped once the port is proven silent again."""
    board = _NumericRefusal(1, measuring=True, interface=0)
    board.measuring = True
    board.next_at = float("inf")          # no frames
    iface = _open(monkeypatch, board)
    assert iface.session_streaming_here_at_open is None
    assert board.errq == []
    assert STOP not in board.written


def _verify_then_query(query):
    """A verify callback that reads *IDN?, then writes ``query`` and
    returns without reading its reply."""
    def verify(port):
        port.write(IDN)
        assert identity_line(port.readline().decode().strip())
        port.write(query)
        return True
    return verify


def test_r8_f5_a_verify_reply_in_flight_is_never_the_condition(
        monkeypatch):
    """r7 #5: the verify callback leaves an interface query whose reply
    `1` comes 0.45 s later. It lands in the guard before the first query
    (marking the port, then proven silent), never in a reply window."""
    board = _Board(measuring=True, interface=1,
                   timed={IFACE.strip(): [0.45], COND.strip(): [0.13]})
    monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: board)
    iface = SerialInterface("FAKEPORT")
    iface.verify = _verify_then_query(IFACE)
    iface.probe_session = True
    assert iface.open() is True
    assert iface.session_bytes_at_open > 0
    assert iface.session_condition_at_open == 16
    assert iface.session_active_at_open is True
    assert STOP not in board.written


@pytest.mark.parametrize("before", ["recording", "idle"])
def test_r8_f6_an_unconfirmed_stop_leaves_session_active_unknown(
        monkeypatch, before):
    """r7 #6: STOP sent, the condition unreadable: session_active is None,
    not what connect read, in both directions."""
    board = _Board(sd_logging=(before == "recording"))
    dev, _ = _connect(monkeypatch, board)
    assert dev.session_active is (before == "recording")
    if before == "idle":
        board.sd_logging = True           # started elsewhere
        board.stop_works = False          # and STOP is ignored
    board.answers_cond = False
    monkeypatch.setattr(SerialInterface, "SESSION_STOP_CONFIRM_S", 0.5)
    with pytest.raises(CommandError, match="not confirmed"):
        dev.stop_session()
    assert dev.session_active is None
    assert dev.session_condition is None


# ------------------------------------------------ r8: the new rules, one each

@pytest.mark.parametrize("hz", [1, 3])
def test_r8_a_slow_stream_pours_and_is_stopped_before_any_query(
        monkeypatch, hz):
    """Its bytes come back after a gap: a stream to this port. With
    stop_running=True, STOP is the first write, then 2.5 s of silence, then
    the state."""
    board = _SlowStream(hz)
    iface = _open(monkeypatch, board, stop_running=True)
    assert board.written[:2] == [STOP, COND]
    assert board.measuring is False
    assert iface.session_stopped_at_open is True
    assert iface.session_condition_at_open == 0


def test_r8_a_1_hz_frame_after_0_8_s_is_still_heard(monkeypatch):
    """The silent listen is 1.2 s, longer than the 1 s frame period: a
    1 Hz stream whose first frame comes 0.85 s into the listen is heard
    and stopped, never met inside a reply window."""
    board = _SlowStream(1, first_s=0.95)
    iface = _open(monkeypatch, board, stop_running=True)
    assert board.written[0] == STOP
    assert iface.session_stopped_at_open is True


@pytest.mark.parametrize("kw, cond", [(dict(), 0),
                                      (dict(sd_logging=True), 1024)],
                         ids=["idle", "sd-only"])
def test_r8_one_leftover_burst_is_not_a_stream(monkeypatch, kw, cond):
    """One burst (three chunks within 0.2 s), then silence: a leftover. No
    STOP; the port is proven after 2.5 s of silence and read once."""
    board = _Board(**kw)
    t0 = time.monotonic()
    board._timed = [[t0, CHUNK], [t0 + 0.1, CHUNK], [t0 + 0.2, CHUNK]]
    start = time.monotonic()
    iface = _open(monkeypatch, board)
    assert STOP not in board.written
    assert board.written[0] == COND and board.written.count(COND) == 1
    assert iface.session_bytes_at_open == 3 * len(CHUNK)
    assert iface.session_condition_at_open == cond
    assert time.monotonic() - start >= 2.5


def test_r8_a_second_burst_after_a_gap_is_a_stream(monkeypatch):
    """Two bursts 0.6 s apart: the bytes came back, so a stream."""
    board = _Board(sd_logging=True)
    t0 = time.monotonic()
    board._timed = [[t0 + 0.2, CHUNK], [t0 + 0.8, CHUNK]]
    monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: board)
    with pytest.raises(StreamRunningError):
        NyquistDevice.connect("FAKEPORT")
    assert board.written == []
    assert board.sd_logging is True


def test_r8_a_late_byte_in_the_guard_marks_the_port(monkeypatch):
    """A byte 1.0 s into the listen (after 0.3 s, inside the guard) is
    heard: the port must then stay silent for 2.5 s before the query."""
    board = _Board(sd_logging=True)

    def verify(port):
        port._timed.append([time.monotonic() + 1.0, b"7\r\n"])
        return True
    monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: board)
    iface = SerialInterface("FAKEPORT")
    iface.verify = verify
    iface.probe_session = True
    start = time.monotonic()
    assert iface.open() is True
    assert iface.session_bytes_at_open == 3
    assert iface.session_condition_at_open == 1024
    assert time.monotonic() - start >= 3.5
    assert STOP not in board.written


def test_r8_a_quiet_port_costs_only_the_listen_and_the_guard(monkeypatch):
    """Nothing heard: the first query follows 1.2 s of silence, no more."""
    board = _Board()
    start = time.monotonic()
    iface = _open(monkeypatch, board)
    took = time.monotonic() - start
    assert board.written == [COND, ECHO]
    assert iface.session_condition_at_open == 0
    assert 1.2 <= took < 2.0


@pytest.mark.parametrize("stop_running, stopped", [(None, False),
                                                   (True, True)])
def test_r8_an_anomaly_in_a_reply_window_is_unknown(
        monkeypatch, stop_running, stopped):
    """A frame byte inside the condition window of a proven port: the read
    is UNKNOWN, never parsed; nothing is stopped by default, and an
    explicit True stops (and, the owed reply lost, raises: not confirmed)."""
    board = _Board(sd_logging=True, once_after={COND.strip(): CHUNK})
    if stopped:
        monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: board)
        with pytest.raises(DAQiFiConnectionError, match="not confirmed"):
            NyquistDevice.connect("FAKEPORT", stop_running=True)
        assert STOP in board.written
        assert board.sd_logging is False
        return
    iface = _open(monkeypatch, board, stop_running=stop_running)
    assert (STOP in board.written) is stopped
    assert board.sd_logging is not stopped
    if not stopped:
        assert iface.session_condition_at_open is None
        assert iface.session_active_at_open is None
        assert iface.session_stream_pouring_at_open is True


def test_r8_a_byte_right_after_a_clean_reply_is_an_anomaly(monkeypatch):
    """A frame in the same read as the reply line: the read is UNKNOWN."""
    board = _TailAfterReply(measuring=True, interface=1)
    iface = _open(monkeypatch, board)
    assert iface.session_condition_at_open is None
    assert STOP not in board.written


def test_r8_silence_is_proven_again_after_a_timeout(monkeypatch):
    """The condition reply is cut by the cap (`10` at 0.5 s, `24` at 1.2 s)
    and matched as the owed reply. Before the next query the port must be
    silent 2.5 s, so a stray line 1 s later is judged, not read: it takes
    the match back, the query is owed again, and the read is UNKNOWN."""
    board = _Board(sd_logging=True, split=(2, 1),
                   timed={COND.strip(): [0.5, 1.2]})
    real_write = board.write

    def write(data):
        n = real_write(data)
        if data == COND and board.written.count(COND) == 1:
            board._timed.append([time.monotonic() + 2.2, b"0\r\n"])
        return n
    board.write = write
    iface = _open(monkeypatch, board)
    assert board.written.count(COND) == 1
    assert iface.session_condition_at_open is None
    assert iface.probe_may_have_left_errors is True


def test_r8_an_owed_reply_is_waited_for_then_asked_again(monkeypatch):
    """A reply cut by the cap completes as the owed reply; after 2.5 s of
    silence the query is asked again and read."""
    board = _Board(sd_logging=True, split=(2, 1),
                   timed={COND.strip(): [0.5, 1.2]})
    start = time.monotonic()
    iface = _open(monkeypatch, board)
    assert board.written[:2] == [COND, COND]
    assert iface.session_condition_at_open == 1024
    assert time.monotonic() - start >= 1.2 + 1.2 + 2.5


def test_r8_a_reply_owed_after_an_anomaly_is_never_waited_for(monkeypatch):
    """A stray line lands before the condition reply (an anomaly), and a
    reply-shaped `0` comes 0.5 s later. The owed reply can no longer be
    told apart, so nothing waits for it: the state and the identity stay
    unreadable on this connection, and connect raises."""
    board = _Board(sd_logging=True, packet_after={COND.strip(): b"\x00\r\n"})
    real_write = board.write

    def write(data):
        n = real_write(data)
        if data == COND:
            board._timed.append([time.monotonic() + 0.5, b"0\r\n"])
        return n
    board.write = write
    monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: board)
    monkeypatch.setattr(NyquistDevice, "refresh_metadata",
                        lambda self, timeout=2.0: None)
    with pytest.raises(DAQiFiConnectionError, match="identity"):
        NyquistDevice.connect("FAKEPORT")
    assert board.written.count(IDN) == 0
    assert STOP not in board.written


def test_r8_a_1_hz_stream_that_ignores_stop_is_not_confirmed(monkeypatch):
    """After STOP the port must stay silent 2.5 s, longer than the 1 s
    frame period, so a 1 Hz stream that ignores STOP is never confirmed."""
    board = _SlowStream(1, stop_works=False)
    monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: board)
    with pytest.raises(DAQiFiConnectionError, match="did not stop"):
        NyquistDevice.connect("FAKEPORT", stop_running=True)
    assert board.written == [STOP]
    assert board.is_open is False


class _LingeringStop(_SlowStream):
    """STOP takes 2 s to stop the stream (an SD close, say)."""

    stop_at = None

    def _handle(self, line):
        if line == STOP.strip():
            self._line = line
            self.stop_at = time.monotonic() + 2.0
            return
        super()._handle(line)

    @property
    def in_waiting(self):
        if self.stop_at is not None and time.monotonic() >= self.stop_at:
            self.measuring = self.usb_stream = False
        return _SlowStream.in_waiting.fget(self)


def test_r8_a_stream_that_takes_2_s_to_stop_is_waited_out(monkeypatch):
    """The silence after STOP may begin up to 6 s later (the firmware's
    SD close bound plus margin)."""
    board = _LingeringStop(10)
    start = time.monotonic()
    iface = _open(monkeypatch, board, stop_running=True)
    assert board.written[0] == STOP
    assert iface.session_stopped_at_open is True
    assert time.monotonic() - start >= 2.0 + 2.5


def test_r8_an_sd_close_holding_the_confirm_reply_2_s_is_waited_out(
        monkeypatch):
    """The firmware may hold SCPI up to 5 s closing the file after STOP. The
    2.5 s proof of silence absorbs part of it; the condition reply that
    follows can still be ~2 s late, and stop_session() waits for it rather
    than calling the stop unconfirmed."""
    board = _Board(sd_logging=True, timed={COND.strip(): [0, 2.0]})
    dev, _ = _connect(monkeypatch, board)
    assert dev.session_active is True
    dev.stop_session()
    assert dev.session_condition == 0
    assert dev.session_active is False


def test_r8_errors_the_probe_could_not_pop_are_popped_by_connect(
        monkeypatch):
    """A leftover burst on an idle board may have left errors queued; the
    probe pops at most SESSION_ERROR_POPS per drain. When more are queued
    than it may pop, connect pops the rest even though no session is
    running, so the next setter's SYSTem:ERRor? reads only its own."""
    board = _Board()
    board.errq.extend([-113] * 60)
    t0 = time.monotonic()
    board._timed = [[t0, CHUNK], [t0 + 0.1, CHUNK]]
    dev, _ = _connect(monkeypatch, board)
    assert dev.session_active is False
    assert board.written.count(STOP) == 0
    assert board.errq == []
    assert board.written.count(STOP) == 0
    assert board.errq == []


def test_r8_a_refused_condition_after_stop_is_popped(monkeypatch):
    """Firmware that does not know STATus:OPERation:CONDition? answers -113
    and queues it. stop_session() cannot confirm the stop and says so, but
    the -113 its own read queued is popped, so power_up()'s SYSTem:ERRor?
    reads only its own result."""
    board = _Board(sd_logging=True, answers_cond="error")
    dev, _ = _connect(monkeypatch, board)
    assert board.errq == []
    with pytest.raises(CommandError):
        dev.stop_session()
    assert board.errq == []
    dev.power_up()                        # must not raise CommandError


def test_r8_open_pops_what_one_read_could_not(monkeypatch):
    """SerialInterface on its own (no NyquistDevice to drain after it): a
    leftover heard on an idle board, with more errors queued than one drain
    may pop. open() keeps popping at the end of its probe until the queue
    reads empty, and then reports nothing left to pop."""
    board = _Board()
    board.errq.extend([-113] * 30)
    t0 = time.monotonic()
    board._timed = [[t0, CHUNK], [t0 + 0.1, CHUNK]]
    iface = _open(monkeypatch, board)
    assert iface.session_active_at_open is False
    assert board.errq == []
    assert iface.probe_may_have_left_errors is False


class _GarbledFirstCond(_Board):
    """A host that died mid-write left half a command in the firmware's
    input buffer: our first condition query lands on the end of it, so the
    line is undefined (-113, queued). The board is busy, so that refusal
    comes after the read timed out; the retry is answered normally."""

    garbled = False

    def _handle(self, line):
        if line == COND.strip() and not self.garbled:
            self.garbled = True
            self._line = line
            self._unknown()
            return
        super()._handle(line)


def test_r8_a_late_refusal_of_a_timed_out_read_is_popped(monkeypatch):
    """The timed-out read marked the queue, so the late -113 is popped even
    though the retry read the condition cleanly. An idle board: nothing
    else in open() pops the queue there (a session's echo setter does)."""
    board = _GarbledFirstCond(timed={COND.strip(): [1.06]})
    iface = _open(monkeypatch, board)
    assert board.garbled is True
    assert iface.session_condition_at_open == 0
    assert board.errq == []
    assert iface.probe_may_have_left_errors is False


class _WholeFrameAfterReply(_TailAfterReply):
    """The interface reply, then a whole frame 50 ms later in one read. The
    frame begins and ends with a line feed, so it splits into blank lines
    and one complete binary line with no rest left over."""

    def _handle(self, line):
        if line == IFACE.strip():
            self._line = line
            self._rx += b"%d\r\n" % self.interface
            self._timed.append([time.monotonic() + 0.05, self.FRAME])
            return
        _Board._handle(self, line)


def test_r8_a_whole_binary_line_after_a_clean_reply_is_an_anomaly(
        monkeypatch):
    """A complete line holding bytes no reply holds is stream data, not
    filler: the interface read is UNKNOWN (r10: the frame follows the
    interface reply, whose tail only _judge guards)."""
    assert _WholeFrameAfterReply.FRAME.endswith(b"\n")
    board = _WholeFrameAfterReply(measuring=True, interface=1)
    iface = _open(monkeypatch, board)
    assert iface.session_condition_at_open == 16
    assert iface.session_streaming_here_at_open is None
    assert STOP not in board.written


def test_r8_a_late_reply_behind_its_echo_is_matched(monkeypatch):
    """Echo on: the condition read times out, and the echo and reply come
    1.5 s later, outside any window. The echo is filler and the reply is
    matched as the one owed, so the read succeeds rather than turning
    UNKNOWN."""
    board = _Board(sd_logging=True, echo=True,
                   timed={COND.strip(): [1.5]})
    iface = _open(monkeypatch, board)
    assert iface.session_condition_at_open == 1024
    assert iface.session_active_at_open is True
    assert STOP not in board.written


def test_r8_a_query_after_a_timed_out_read_waits_for_proven_silence(
        monkeypatch):
    """Every condition reply is 1.5 s late, so each read times out and its
    reply comes outside the window, until the read budget runs out. The
    error-queue pop that follows is still a query, so it is written only
    after SESSION_PROVE_S of silence since the last late reply: a timeout
    leaves the port unproven even once its reply has come."""
    board = _Board(sd_logging=True,
                   timed={COND.strip(): [1.5] * 8})
    stamps = []
    real_write = board.write

    def write(data):
        stamps.append((time.monotonic(), bytes(data)))
        return real_write(data)
    board.write = write
    iface = _open(monkeypatch, board)
    assert iface.session_condition_at_open is None
    last_reply = max(t for t, d in stamps if d == COND) + 1.5
    first_pop = min(t for t, d in stamps if d == ERRQ)
    assert first_pop - last_reply >= SerialInterface.SESSION_PROVE_S - 0.05


def test_r8_a_stream_that_starts_after_the_listen_and_ignores_stop_raises(
        monkeypatch):
    """The port is silent through the listen; the stream (a START the last
    host sent as it died) begins at 2 s, after the board was read as
    streaming to USB and stop_running=True sent STOP. STOP is ignored and
    the port never goes quiet: connect raises instead of returning on a
    running stream."""
    board = _SlowStream(5, first_s=2.0, stop_works=False)
    monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: board)
    with pytest.raises(DAQiFiConnectionError, match="did not stop"):
        NyquistDevice.connect("FAKEPORT", stop_running=True)
    assert board.written[:3] == [COND, IFACE, STOP]
    assert board.is_open is False


def test_r8_an_out_of_range_interface_is_unknown(monkeypatch):
    """SYSTem:STReam:INTerface? answers 0-3; a 7 is not a value this board
    gives, so the interface is UNKNOWN, and a measuring board whose
    interface is unknown may be streaming here."""
    board = _Board(measuring=True, interface=7)
    iface = _open(monkeypatch, board, stop_running=False)
    assert iface.session_condition_at_open == 16
    assert iface.session_streaming_here_at_open is None
    assert iface.session_stream_pouring_at_open is True
    assert STOP not in board.written


class _CondTerminatorLate(_Board):
    """At the `nth` state query, the reply line arrives at once but its
    line break is held back until the test sends it."""

    nth = 2
    seen = 0

    def _handle(self, line):
        if line == COND.strip():
            self.seen += 1
            if self.seen == self.nth:
                self._line = line
                self._rx += state_reply((16 if self.measuring else 0)
                                        | (1024 if self.sd_logging else 0))[:-2]
                return
        super()._handle(line)


def test_r8_stop_session_keeps_the_part_of_an_owed_reply_already_read(
        monkeypatch):
    """r8 #7: a first stop_session() on a recording that ignores STOP reads
    the state line (`...;1024`) but never its line break, so it cannot confirm and raises. The
    retry keeps that part across its own STOP and its new proof of
    silence: when the line break lands 3 s later, after the proof, it
    completes the owed reply, and the retry's own read confirms the stop."""
    board = _CondTerminatorLate(sd_logging=True, stop_works=False)
    dev, _ = _connect(monkeypatch, board)
    with pytest.raises(CommandError, match="not confirmed"):
        dev.stop_session()
    assert dev.session_active is None
    board.stop_works = True
    board._timed.append([time.monotonic() + 3.0, b"\r\n"])
    dev.stop_session()
    assert dev.session_condition == 0
    assert dev.session_active is False
    assert board.sd_logging is False


# ============================================ r9: connect never stops alone

@pytest.mark.parametrize("hz", [1, 3])
def test_r9_a_slow_stream_pouring_in_raises_with_nothing_written(
        monkeypatch, hz):
    """Operator policy (r9): the default never stops. A 1 or 3 Hz stream
    pours into the port; connect() raises StreamRunningError having written
    nothing, and the stream keeps running."""
    board = _SlowStream(hz)
    monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: board)
    with pytest.raises(StreamRunningError, match="stop_running=True"):
        NyquistDevice.connect("FAKEPORT")
    assert board.written == []
    assert board.measuring is True
    assert board.is_open is False


@pytest.mark.parametrize("kw, active", [
    ({}, False),
    ({"sd_logging": True}, True),
    ({"measuring": True, "interface": 1}, True),
], ids=["idle", "sd-recording", "wifi-stream"])
def test_r9_a_quiet_port_connects_and_reports_the_session(monkeypatch, kw,
                                                          active):
    """Nothing pours in: connect() returns, reports what runs, and writes
    no STOP byte, whether the board is idle, recording to SD, or streaming
    over Wi-Fi."""
    board = _Board(**kw)
    dev, calls = _connect(monkeypatch, board)
    assert not any(b"STReam:STOP" in w for w in board.written)
    assert dev.session_active is active
    assert dev.session_stopped_at_connect is False
    assert calls == [2.0]
    assert board.sd_logging is kw.get("sd_logging", False)
    assert board.measuring is kw.get("measuring", False)


def test_r9_true_with_an_unreadable_condition_after_stop_raises(monkeypatch):
    """stop_running=True: STOP went out and the port went quiet, but the
    condition cannot be read (firmware that does not know the query), so
    the stop is not confirmed: connect() raises, loudly."""
    board = _Board(sd_logging=True, answers_cond="error")
    monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: board)
    with pytest.raises(DAQiFiConnectionError, match="not confirmed") as info:
        NyquistDevice.connect("FAKEPORT", stop_running=True)
    assert info.value.session_condition is None
    assert STOP in board.written
    assert board.is_open is False


# ------------------------------------- r9: r8 findings on the paths kept

class _SlowPlainReply(_Board):
    """SYSTem:POWer:STATe? is answered `1`, but only 3.73 s later."""

    POWER = b"SYSTem:POWer:STATe?"

    def _handle(self, line):
        if line == self.POWER:
            self._line = line
            self._timed.append([time.monotonic() + 3.73, b"1\r\n"])
            return
        super()._handle(line)


def test_r9_r8f3_a_late_plain_reply_never_confirms_an_ignored_stop(
        monkeypatch):
    """r8 #3, the auditor's board: a plain query times out, its reply `1`
    comes 3.73 s after it, and the caller stops at once. The recording
    ignores STOP; the real condition reply is 0.42 s late. The late `1` is
    never the condition (r10: it cannot have the state's shape): the stop
    is not confirmed and stop_session() raises."""
    board = _SlowPlainReply(sd_logging=True, stop_works=False,
                            timed={COND.strip(): [0, 0.42]})
    dev, _ = _connect(monkeypatch, board)
    assert dev._comm.send_query("SYSTem:POWer:STATe?") == ""
    with pytest.raises(CommandError, match="not confirmed"):
        dev.stop_session()
    assert dev.session_active is None
    assert board.sd_logging is True


def test_r9_r8f4_an_unterminated_tail_after_the_reply_is_foreign(
        monkeypatch):
    """r8 #4, the auditor's board: after STOP, a stray `0` line lands just
    before the real condition reply, which is cut after two bytes: the
    window holds `0\\r\\n10`, the rest `24\\r\\n` comes 200 ms later. The
    unterminated `10` after the reply line is foreign: the read is unknown,
    so the ignored stop is not confirmed."""
    board = _Board(sd_logging=True, stop_works=False)
    dev, _ = _connect(monkeypatch, board)
    board.once_after = {COND.strip(): b"0\r\n"}
    board.split = (2, 20)
    with pytest.raises(CommandError):
        dev.stop_session()
    assert dev.session_active is not False
    assert board.sd_logging is True


def test_r9_r8f5_a_plain_query_waits_for_an_owed_reply(monkeypatch):
    """r8 #5, the auditor's board: the error-queue pop after the echo
    setter times out (its reply is 45 ms late). The plain *IDN? that follows
    waits for that reply instead of swallowing it, so a later stop_session()
    can still confirm its stop."""
    board = _Board(sd_logging=True, timed={ERRQ.strip(): [1.045]})
    dev, _ = _connect(monkeypatch, board)
    assert dev._device_info["idn"] == IDN_LINE
    dev.stop_session()
    assert dev.session_active is False
    assert dev.session_condition == 0


def test_r9_r8f6_a_failed_confirm_write_leaves_the_state_unknown(
        monkeypatch):
    """r8 #6: STOP ends the recording, then the condition query's write
    fails. Nothing known before the STOP still holds."""
    board = _Board(sd_logging=True)
    dev, _ = _connect(monkeypatch, board)
    assert dev.session_active is True
    board.error_on = COND
    with pytest.raises(CommandError):
        dev.stop_session()
    assert dev.session_active is None
    assert dev.session_condition is None
    assert board.sd_logging is False


class _RefusedFirstIdn(_Board):
    """The first *IDN? is refused (-113, queued); the retry is answered."""

    refused_once = False

    def _handle(self, line):
        if line == b"*IDN?" and not self.refused_once:
            self.refused_once = True
            self._line = line
            self._unknown()
            return
        super()._handle(line)


def test_r9_r8f8_a_refused_first_identity_is_popped(monkeypatch):
    """r8 #8: the retry reads the identity, and the first attempt's -113 is
    popped before connect() returns, so power_up()'s own check reads only
    its own result."""
    board = _RefusedFirstIdn()
    dev, _ = _connect(monkeypatch, board)
    assert board.refused_once is True
    assert dev._device_info["idn"] == IDN_LINE
    assert board.errq == []
    dev.power_up()                        # must not raise CommandError


class _UnquotedRefusal(_Board):
    """Answers the condition query with an unquoted numeric refusal."""

    def _handle(self, line):
        if line == COND.strip():
            self._line = line
            self.errq.append(-113)
            self._later(b"-113,Undefined header\r\n")
            return
        super()._handle(line)


def test_r9_r8f9_an_unquoted_numeric_refusal_is_a_refusal(monkeypatch):
    """r8 #9: `-113,Undefined header` (no quotes) is a refusal, not noise:
    the state is unknown, the -113 is popped, and the board is still
    identified."""
    board = _UnquotedRefusal()
    dev, _ = _connect(monkeypatch, board)
    assert dev._device_info["idn"] == IDN_LINE
    assert dev.session_condition is None
    assert dev.session_active is None
    assert board.errq == []


class _SilentLogQuery(_Board):
    """SYSTem:LOG? is never answered (an empty log, say)."""

    def _handle(self, line):
        if line == b"SYSTem:LOG?":
            self._line = line
            return
        super()._handle(line)


def test_r9_an_unanswered_plain_query_never_blocks_a_stop(monkeypatch):
    """A plain query that is never answered owes nothing (r10: no late
    plain reply can have the state's shape), so a stop right after it is
    confirmed as usual."""
    board = _SilentLogQuery(sd_logging=True)
    dev, _ = _connect(monkeypatch, board)
    assert dev._comm.send_query("SYSTem:LOG?") == ""
    dev.stop_session()
    assert dev.session_active is False
    assert dev.session_condition == 0


# ============================================== r10: r9 findings, one each

class _TenMsClock:
    """A deterministic clock: time.sleep() advances it, nothing else does.
    Integer milliseconds, so deadlines land exactly (the auditor's 10 ms
    polling clock)."""

    def __init__(self):
        self.ms = 0

    def monotonic(self):
        return self.ms / 1000.0

    def sleep(self, seconds):
        self.ms += max(1, round(seconds * 1000))


def test_r10_r9f6_the_listen_polls_once_more_before_it_declares_silence(
        monkeypatch):
    """r9 #6, the auditor's board: verify leaves an interface query whose
    reply `2` lands 1.195 s later, inside the 1.2 s listen but after its
    last poll; the real condition is 0.2 s slow. The listen must poll after
    its deadline, hear the `2`, and prove silence before any query, so the
    stale `2` is never read as the condition."""
    clock = _TenMsClock()
    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    monkeypatch.setattr(time, "sleep", clock.sleep)
    board = _Board(sd_logging=True, interface=2,
                   timed={IFACE.strip(): [1.195], COND.strip(): [0.20]})
    monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: board)
    iface = SerialInterface("FAKEPORT")
    iface.verify = _verify_then_query(IFACE)
    iface.probe_session = True
    assert iface.open() is True
    assert iface.session_bytes_at_open > 0          # the `2` was heard
    assert iface.session_condition_at_open == 1024
    assert iface.session_active_at_open is True


class _ReceiveErrorsFirst(_SlowStream):
    """Reading the port fails (EIO) for its first polls; writes work."""

    fail_polls = 3

    @property
    def in_waiting(self):
        if self.fail_polls:
            self.fail_polls -= 1
            raise OSError(5, "Input/output error")
        return _SlowStream.in_waiting.fget(self)


def test_r10_r9f8_a_receive_error_is_never_silence(monkeypatch):
    """r9 #8, the auditor's board: a 1 Hz stream, and the first polls of
    the listen fail with EIO. A failed read proves nothing: connect()
    raises with the state unknown and writes nothing into the stream."""
    board = _ReceiveErrorsFirst(1)
    monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: board)
    with pytest.raises(DAQiFiConnectionError,
                       match="the state is unknown") as info:
        NyquistDevice.connect("FAKEPORT")
    assert board.written == []
    assert info.value.session_condition is None
    assert board.is_open is False


def test_r10_r9f9_a_late_refusal_of_the_first_identity_is_popped(
        monkeypatch):
    """r9 #9, the auditor's board: the first *IDN? is refused, but the
    refusal comes 1.35 s late, after the plain read timed out. Nothing is
    owed for a plain query (r10), so it is an anomaly, which marks the
    queue: the -113 is popped before connect() returns."""
    board = _RefusedFirstIdn(timed={b"*IDN?": [1.35]})
    dev, _ = _connect(monkeypatch, board)
    assert board.refused_once is True
    assert dev._device_info["idn"] == IDN_LINE
    assert board.errq == []
    dev.power_up()                        # must not raise CommandError


def test_r10_r9f10_an_interrupted_stop_leaves_the_state_unknown(
        monkeypatch):
    """r9 #10: the board honours STOP, and the caller interrupts during the
    silence wait that follows. The interrupt propagates, and the device no
    longer claims the recording it may have ended."""
    board = _Board(sd_logging=True)
    dev, _ = _connect(monkeypatch, board)
    assert dev.session_active is True

    def interrupted(self, quiet_s, timeout_s):
        raise KeyboardInterrupt
    monkeypatch.setattr(SerialInterface, "_silence", interrupted)
    with pytest.raises(KeyboardInterrupt):
        dev.stop_session()
    assert board.sd_logging is False
    assert dev.session_active is None
    assert dev.session_condition is None


def test_r10_r9f7_the_reply_tail_is_polled_once_more_after_it_closes(
        monkeypatch):
    """r9 #7, the auditor's recipe: an ignored stop, a stale `0` read at
    once, and the real `1024` 95 ms later, inside the 100 ms tail. The tail
    must be polled after its window closes, see the second line and refuse
    to confirm the stop."""
    board = _Board(sd_logging=True, stop_works=False)
    dev, _ = _connect(monkeypatch, board)
    board.once_after = {COND.strip(): b"0\r\n"}
    board.timed = {COND.strip(): [0.095]}
    with pytest.raises(CommandError):
        dev.stop_session()
    assert board.sd_logging is True
    assert dev.session_active is None


class _DrainFailsOnce(_Board):
    """out_waiting raises EIO once, while ``fail_on`` is draining. The
    command was already written, so the board still answers it."""

    fail_on = None
    _last = b""

    def write(self, data):
        self._last = bytes(data)
        return _Board.write(self, data)

    @property
    def out_waiting(self):
        if self.fail_on is not None and self._last.strip() == self.fail_on:
            self.fail_on = None
            raise OSError(5, "Input/output error")
        return 0

    @out_waiting.setter
    def out_waiting(self, value):
        pass


def test_r10_r9f5_a_query_whose_drain_failed_is_still_owed(monkeypatch):
    """r9 #5, the auditor's recipe: a measuring WiFi board that ignores
    STOP. During stop_session() the interface query is written and its
    drain fails; its `1` comes 2.7 s later. A retry at once must not read
    that `1` as its condition while the real `16` is 0.42 s slow (r10: a
    bare `1` cannot have the state's shape)."""
    board = _DrainFailsOnce(measuring=True, interface=1, stop_works=False)
    dev, _ = _connect(monkeypatch, board)
    board.fail_on = IFACE.strip()
    board.timed = {IFACE.strip(): [2.70]}
    with pytest.raises(CommandError):
        dev.stop_session()
    board.timed = {COND.strip(): [0.42]}
    with pytest.raises(CommandError):
        dev.stop_session()
    assert board.measuring is True
    assert dev.session_active is not False



# ================================== r10: the compound session-state read

SERIAL = IDN_LINE.split(",")[2]
#: The three reply shapes read on hardware (fw main 91a26cff), verbatim but
#: for the serial.
HW_USB_IDLE = (b"*IDN?;:STATus:OPERation:CONDition?\r\n"
               b"DAQiFi,Nq1," + SERIAL.encode() + b",01-02;0\r\nDAQIFI> ")
HW_TCP_IDLE = (b"DAQIFI> *IDN?;:STATus:OPERation:CONDition?\r\n"
               b"DAQiFi,Nq1," + SERIAL.encode() + b",01-02;0\r\nDAQIFI> ")
HW_USB_STREAM = (b"*IDN?;:STATus:OPERation:CONDition?\r\n"
                 b"DAQiFi,Nq1," + SERIAL.encode() + b",01-02;16\r\nDAQIFI> "
                 + b"\t\x08\xb1" + CHUNK)
SQ = SESSION_STATE_QUERY


@pytest.mark.parametrize("raw, cond", [(HW_USB_IDLE, "0"), (HW_TCP_IDLE, "0"),
                                       (HW_USB_STREAM, "16")])
def test_r10_the_hardware_shapes_are_read(raw, cond):
    """The reply line of each shape read on hardware is clean."""
    status, line = classify_reply_window(raw, SQ, REPLY_STATE)
    assert status == "clean"
    assert line == IDN_LINE + ";" + cond


@pytest.mark.parametrize("raw", [
    b"1\r\n",                                       # a late plain reply
    b"3\r\n" + state_reply(0),                      # a split tail first
    b"SYSTem:POWer:STATe?\r\n" + state_reply(0),    # another command's echo
    SQ.encode() + b"\r\n" + SQ.encode() + b"\r\n" + state_reply(0),  # 2 echoes
    b"\r\n" + state_reply(0),                       # an empty line
    IDN_LINE.encode() + b"\r\n0\r\n",               # identity and cond apart
    IDN_LINE.encode() + b"; 0\r\n",                 # a space after ';'
    IDN_LINE.encode() + b";0;1\r\n",                # a tail on the line
    b"DAQiFi,Nq1,0123456789ABCDEF;0\r\n",           # a field missing
    b"DAQiFi,Nq1,NOTHEX,01-02;0\r\n",               # not a serial
    b"12" + state_reply(0),                         # a fragment before it
])
def test_r10_nothing_else_is_the_session_state(raw):
    """r9 #1-#5, #7 by construction: none of these can be the reply."""
    assert classify_reply_window(raw, SQ, REPLY_STATE)[0] == "noisy"


@pytest.mark.parametrize("raw", [IDN_LINE.encode() + b";0",
                                 IDN_LINE.encode() + b";0\r",
                                 IDN_LINE.encode() + b";0\n1\n"])
def test_r10_an_unterminated_state_line_is_not_read(raw):
    """Only a CRLF ends the line: a lone CR or LF is not a terminator."""
    assert classify_reply_window(raw, SQ, REPLY_STATE)[0] == "pending"


def test_r10_a_hardware_shaped_open_reads_the_condition(monkeypatch):
    """The board echoes and prompts exactly as on hardware: the open reads
    the recording, and the bytes it got are the hardware shape."""
    board = _Board(sd_logging=True, echo=True, prompt=b"DAQIFI> ")
    iface = _open(monkeypatch, board)
    assert iface.session_condition_at_open == 1024
    assert iface.session_active_at_open is True


class _OtherBoard(_Board):
    """After the open, the state replies carry ``other`` as the serial."""

    other = None

    def _later(self, data, delay=None):
        if self.other and data.startswith(b"DAQiFi,"):
            data = data.replace(SERIAL.encode(), self.other)
        super()._later(data, delay)


def test_r10_a_state_reply_from_another_board_is_unknown(monkeypatch):
    """The serial must be the one this connection proved at open (in any
    case): another board's reply never confirms the stop."""
    board = _OtherBoard(sd_logging=True)
    dev, _ = _connect(monkeypatch, board)
    board.other = b"1234567890123456"
    with pytest.raises(CommandError, match="no readable reply"):
        dev.stop_session()
    assert board.sd_logging is False      # it stopped; we cannot tell


def test_r10_the_serial_is_compared_in_any_case(monkeypatch):
    """Hex in lower case is the same serial."""
    board = _OtherBoard(sd_logging=True)
    dev, _ = _connect(monkeypatch, board)
    board.other = SERIAL.lower().encode()
    dev.stop_session()
    assert dev.session_condition == 0
    assert dev.session_active is False


class _LatePlain(_Board):
    """Plain queries in ``late`` are answered only by scheduled bytes:
    {line: [[(seconds, bytes), ...] per call, ...]}."""

    def __init__(self, late, **kw):
        super().__init__(**kw)
        self.late = {k: list(v) for k, v in late.items()}

    def _handle(self, line):
        if self.late.get(line):
            self._line = line
            for wait, data in self.late[line].pop(0):
                if wait:
                    self._timed.append([time.monotonic() + wait, data])
                else:
                    self._rx += data
            return
        super()._handle(line)


def _slow_cond(board):
    board.timed = {COND.strip(): [0.42], PLAIN_COND.strip(): [0.42]}


def _never_confirmed(dev, board):
    with pytest.raises(CommandError):
        dev.stop_session()
    assert board.sd_logging is True
    assert dev.session_active is not False


POWER = b"SYSTem:POWer:STATe?"


def test_r10_r9f1_two_late_plain_replies_never_confirm(monkeypatch):
    """r9 #1, the auditor's recipe: two power reads time out, their `1`s
    come 2.40 s and 3.88 s after their writes, and the caller stops at once
    (the real reply 0.42 s late). A bare `1` is not the state's shape."""
    board = _LatePlain({POWER: [[(2.40, b"1\r\n")], [(3.88, b"1\r\n")]]},
                       sd_logging=True, stop_works=False)
    dev, _ = _connect(monkeypatch, board)
    for _ in range(2):
        assert dev._comm.send_query(POWER.decode()) == ""
    _slow_cond(board)
    _never_confirmed(dev, board)


def test_r10_r9f2_a_late_channel_reply_never_confirms(monkeypatch):
    """r9 #2: `CONFigure:ADC:CHANnel? 0` does not end in '?'; its `1`
    comes 3.73 s late."""
    q = b"CONFigure:ADC:CHANnel? 0"
    board = _LatePlain({q: [[(3.73, b"1\r\n")]]},
                       sd_logging=True, stop_works=False)
    dev, _ = _connect(monkeypatch, board)
    assert dev._comm.send_query(q.decode()) == ""
    _slow_cond(board)
    _never_confirmed(dev, board)


def test_r10_r9f3_a_split_plain_reply_never_confirms(monkeypatch):
    """r9 #3: a port mask `123` comes as `12` at once and `3\\r\\n` 2.78 s
    later; the `3` is not the state's shape."""
    q = b"DIO:PORt:STATe?"
    board = _LatePlain({q: [[(0, b"12"), (2.78, b"3\r\n")]]},
                       sd_logging=True, stop_works=False)
    dev, _ = _connect(monkeypatch, board)
    dev._comm.send_query(q.decode())
    _slow_cond(board)
    _never_confirmed(dev, board)


def test_r10_r9f4_a_late_echo_then_reply_never_confirms(monkeypatch):
    """r9 #4: a board that refuses the mid-session echo setter echoes the
    power query 1.20 s late and answers `1` at 3.84 s."""
    board = _LatePlain({POWER: [[(1.20, POWER + b"\r\n"),
                                 (3.84, b"1\r\n")]]},
                       sd_logging=True, stop_works=False,
                       refuses_midsession=True)
    dev, _ = _connect(monkeypatch, board)
    assert dev._comm.send_query(POWER.decode()) == ""
    _slow_cond(board)
    _never_confirmed(dev, board)


class _EchoAfterState(_Board):
    """After the open, a copy of the query's echo follows the state line."""

    after = False

    def _later(self, data, delay=None):
        if self.after and data.startswith(b"DAQiFi,"):
            data += COND
        super()._later(data, delay)


def test_r10_only_a_bare_prompt_may_follow_the_state_line(monkeypatch):
    """Every state read is on a port proven silent, so a whole line after
    the state line, even the query's echo, makes the read unknown."""
    board = _EchoAfterState(sd_logging=True)
    dev, _ = _connect(monkeypatch, board)
    board.after = True
    with pytest.raises(CommandError, match="no readable reply"):
        dev.stop_session()
    assert dev.session_active is None


def test_r10_each_open_proves_its_own_serial(monkeypatch):
    """The serial is pinned per open: the same interface reopened on
    another board reads that board's state."""
    first = _Board(sd_logging=True)
    second = _OtherBoard(sd_logging=True)
    second.other = b"1234567890123456"
    boards = [first, second]
    monkeypatch.setattr(comm_mod.serial, "Serial",
                        lambda *a, **k: boards.pop(0))
    iface = SerialInterface("FAKEPORT")
    iface.probe_session = True
    assert iface.open() is True
    assert iface.session_condition_at_open == 1024
    iface.close()
    assert iface.open() is True
    assert iface.session_condition_at_open == 1024


class _Trailing(_Board):
    """After the open, ``trail`` arrives ``trail_s`` after each state line."""

    trail = None
    trail_s = 0.095

    def _later(self, data, delay=None):
        super()._later(data, delay)
        if self.trail is not None and data.startswith(b"DAQiFi,"):
            self._timed.append([time.monotonic() + self.trail_s, self.trail])


def test_r10_a_line_in_the_last_tail_interval_is_an_anomaly(monkeypatch):
    """r9 #7 on the 10 ms clock: a line lands 95 ms after the state line,
    inside the 100 ms tail but after its last sleep began. The tail is
    polled once more after it closes, sees it, and the stop is not
    confirmed."""
    board = _Trailing(sd_logging=True)
    dev, _ = _connect(monkeypatch, board)
    clock = _TenMsClock()
    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    monkeypatch.setattr(time, "sleep", clock.sleep)
    board.trail = COND
    with pytest.raises(CommandError, match="no readable reply"):
        dev.stop_session()
    assert dev.session_active is None


class _IfaceRest(_Board):
    """The interface reply is followed by an unterminated `10`."""

    def _later(self, data, delay=None):
        if self._line == IFACE.strip():
            data += b"10"
        super()._later(data, delay)


def test_r10_an_unterminated_rest_after_the_interface_is_foreign(
        monkeypatch):
    """r8 #4 for the interface read: a rest that is not a prompt makes it
    unknown, and a measuring board with an unknown interface may be
    streaming here."""
    board = _IfaceRest(measuring=True, interface=1)
    iface = _open(monkeypatch, board)
    assert iface.session_condition_at_open == 16
    assert iface.session_streaming_here_at_open is None
    assert iface.session_stream_pouring_at_open is True


# ============== pc#307 follow-up: residuals r10 #4-#6, merge audit #5-#7
#
# Each test is the audit's own recipe and fails on the merged pc#307
# (88f80f68).

@pytest.mark.parametrize("late_s", [1.06, 1.1])
def test_fu_a_late_identity_refusal_in_the_deferred_branch_is_popped(
        monkeypatch, late_s):
    """r10 #4 / merge audit #5: a quiet USB session defers the metadata and
    reads the identity with query_identity(). Its first attempt is refused
    (-113 queued) and the refusal comes after the read timed out; matched
    late, the retry succeeds. The -113 must be popped before connect()
    returns, so power_up()'s own check reads only its own result."""
    board = _RefusedFirstIdn(measuring=True, interface=0,
                             timed={b"*IDN?": [late_s]})
    dev, _ = _connect(monkeypatch, board)
    assert board.refused_once is True
    assert dev._device_info["idn"] == IDN_LINE
    assert dev.session_active is True
    assert board.errq == []
    dev.power_up()                        # must not raise CommandError


def test_fu_b_a_verify_error_reply_discarded_at_open_is_popped(monkeypatch):
    """r10 #5: the verify callback writes a query this firmware does not
    know and returns without reading the refusal. open() discards the
    unread bytes before the probe, so nothing heard marks the queue; the
    -113 must still be popped before connect() returns."""
    board = _CondButNoInterface()
    dev, _ = _connect(monkeypatch, board,
                      verify=_verify_then_query(IFACE))
    assert dev.session_active is False
    assert board.errq == []
    dev.power_up()                        # must not raise CommandError


def _verify_reads_its_refusal(query):
    """A feature-detect verify callback that writes ``query``, reads its
    reply in full (the refusal on firmware that does not know it), and
    falls back to *IDN? -- what connect()'s docstring asks of a callback."""
    def verify(port):
        port.write(query)
        reply = port.readline()
        if b"ERROR" in reply or not reply.strip():
            port.write(IDN)
            reply = port.readline()
        return b"DAQiFi" in reply
    return verify


def test_fu_b2_a_verify_that_reads_its_own_refusal_is_popped(monkeypatch):
    """Final gate r2: the callback reads its own refused reply in full, so
    open() finds nothing unread. The -113 is queued all the same and must
    be popped before connect() returns, or the next setter fails."""
    board = _CondButNoInterface()
    dev, _ = _connect(monkeypatch, board,
                      verify=_verify_reads_its_refusal(IFACE))
    assert dev.session_active is False
    assert board.errq == []
    dev.power_up()                        # must not raise CommandError


def test_fu_b3_an_older_error_cleared_after_a_good_verify_is_reported(
        monkeypatch, caplog):
    """Coordinator, final gate r2: a verify that succeeds, with an older,
    unrelated error already queued. The pop after the verify clears it, so
    it must be reported (probe_errors_cleared and a WARNING), never dropped
    unseen."""
    board = _CondButNoInterface()
    board.errq.append(-200)               # queued before this connection
    with caplog.at_level("WARNING"):
        dev, _ = _connect(monkeypatch, board,
                          verify=_verify_reads_its_refusal(IDN))
    assert board.errq == []
    assert [e.split(",")[0] for e in dev.probe_errors_cleared] == ["-200"]
    assert any("-200" in r.getMessage() for r in caplog.records)
    dev.power_up()                        # must not raise CommandError


class _LostFirstRefusal(_Board):
    """The first plain *IDN? is refused (-113 queued), but the refusal's
    bytes are lost on the way; the retry is answered."""

    lost_once = False

    def _handle(self, line):
        if line == b"*IDN?" and not self.lost_once:
            self.lost_once = True
            self._line = line
            self.errq.append(-113)
            return
        super()._handle(line)


def test_fu_d_a_lost_first_identity_refusal_is_popped(monkeypatch):
    """Merge audit #6: on an idle board the first plain *IDN? queues -113
    and its reply never arrives; the identity retry is answered. The queue
    must be popped before connect() returns."""
    board = _LostFirstRefusal()
    dev, _ = _connect(monkeypatch, board)
    assert board.lost_once is True
    assert dev._device_info["idn"] == IDN_LINE
    assert dev.session_active is False
    assert board.errq == []
    dev.power_up()                        # must not raise CommandError


@pytest.mark.parametrize("make", [
    lambda: _LostFirstRefusal(),
    lambda: _RefusedFirstIdn(measuring=False, interface=0),
], ids=["lost_first_idn", "refused_first_idn"])
def test_fu_d2_connects_own_queue_clear_reports_an_older_error(
        monkeypatch, caplog, make):
    """Final gate r3 #0: connect()'s own drain_errors() pop (device.py),
    reached by a lost or refused first *IDN?, clears an older error too.
    It must be reported in probe_errors_cleared and logged, not dropped."""
    board = make()
    board.errq.append(-200)               # queued before this connection
    with caplog.at_level("WARNING"):
        dev, _ = _connect(monkeypatch, board)
    assert board.errq == []
    codes = [e.split(",")[0] for e in dev.probe_errors_cleared]
    assert "-200" in codes
    assert any("-200" in r.getMessage() for r in caplog.records)
    dev.power_up()                        # must not raise CommandError


def test_fu_b5_a_late_probe_pop_is_still_reported(monkeypatch, caplog):
    """Final gate r3 #1: the probe's SYSTem:ERRor? reply comes after its
    1 s window. The board has already popped the older -200, so the late
    reply is recorded when it is matched."""
    board = _CondButNoInterface(timed={b"SYSTem:ERRor?": [1.2]})
    board.errq.append(-200)
    with caplog.at_level("WARNING"):
        dev, _ = _connect(monkeypatch, board,
                          verify=_verify_reads_its_refusal(IDN))
    assert board.errq == []
    assert "-200" in [e.split(",")[0] for e in dev.probe_errors_cleared]
    assert any("-200" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("fail", ["write", "read"])
def test_fu_c_an_applied_stop_whose_confirm_fails_forgets_sd_sizes(
        monkeypatch, fail):
    """r10 #6 / merge audit #7: a listing cached a size, then a recording
    from another transport grew the file. stop_session(): STOP applies,
    but the confirmation fails (its write raises, or its reply never
    comes). It raises and marks the session unknown, and the cached size
    must be forgotten too: sd_get_file_size() answers the cache-miss 0."""
    board = _Board()
    dev, _ = _connect(monkeypatch, board)
    dev._file_sizes = {"DAQiFi/log.bin": 3}
    assert dev.sd_get_file_size("DAQiFi/log.bin") == 3
    board.sd_logging = True               # recording started elsewhere
    if fail == "write":
        board.error_on = COND
    else:
        board.answers_cond = False
        monkeypatch.setattr(SerialInterface, "SESSION_STOP_CONFIRM_S", 0.5)
    with pytest.raises(CommandError):
        dev.stop_session()
    assert board.sd_logging is False      # the STOP was applied
    assert dev.session_active is None
    assert dev.sd_get_file_size("DAQiFi/log.bin") == 0


@pytest.mark.parametrize("late_s", [1.05, 2.0, 6.3],
                         ids=["just_late", "late", "near_the_budget"])
def test_fu_e0_a_pop_reply_late_past_its_window_is_waited_for(
        monkeypatch, caplog, late_s):
    """Final gate r4 #0: on a verify connect the probe's SYSTem:ERRor?
    reply comes 1.05 s after the write, just past its 1 s window. The drain
    must wait for it, not abandon it: abandoned, it was owed when open()'s
    echo setter ran, which swallowed it unrecorded, added ~13 s to connect()
    and left every later command waiting out the owed reply."""
    # The drain waits for the owed reply through _ready, for up to
    # SESSION_READ_BUDGET_S after its 1 s window: 6.3 s is near that end.
    board = _CondButNoInterface(timed={b"SYSTem:ERRor?": [late_s]})
    board.errq.append(-200)
    t0 = time.monotonic()
    with caplog.at_level("WARNING"):
        dev, _ = _connect(monkeypatch, board,
                          verify=_verify_reads_its_refusal(IDN))
    took = time.monotonic() - t0
    assert board.errq == []
    assert "-200" in [e.split(",")[0] for e in dev.probe_errors_cleared]
    assert any("-200" in r.getMessage() for r in caplog.records)
    assert dev._comm._outstanding is None
    # Measured on this fake: about late_s + 4.3 s (the silence proof, the
    # pop that reads the queue empty, the echo setter and the state reads).
    assert took < late_s + 6.0, took
    t1 = time.monotonic()
    dev.power_up()                        # must not raise CommandError
    assert time.monotonic() - t1 < 3.0


def test_fu_e5_a_pop_reply_later_than_the_budget_is_left_owed_with_a_warning(
        monkeypatch, caplog):
    """A probe SYSTem:ERRor? reply later than the drain's wait (1 s window
    plus SESSION_READ_BUDGET_S) is left owed, as on main (#320), and the
    possible loss is said once, at WARNING. A later read that waits for it
    (main's own _ready) may still record it, as here at 9 s."""
    board = _CondButNoInterface(timed={b"SYSTem:ERRor?": [9.0]})
    board.errq.append(-200)
    with caplog.at_level("WARNING"):
        dev, _ = _connect(monkeypatch, board,
                          verify=_verify_reads_its_refusal(IDN))
    said = [r for r in caplog.records
            if "probe is owed did not arrive" in r.getMessage()]
    assert len(said) == 1, [r.getMessage() for r in caplog.records]
    assert "-200" in [e.split(",")[0] for e in dev.probe_errors_cleared]
    assert board.errq == []


def _errq_writes(board):
    return sum(1 for w in board.written if w.strip() == b"SYSTem:ERRor?")


class _OneStrayLineThenMute(_Board):
    """Answers nothing; prints one foreign line 2 s after open (a board of
    another kind reset by DTR, or one that wedges after a banner)."""

    def __init__(self):
        super().__init__()
        self._timed.append([time.monotonic() + 2.0, b"hello world\r\n"])

    def _handle(self, line):
        self._line = line


def test_fu_e7_a_mute_board_after_a_stray_line_is_not_popped_18_times(
        monkeypatch):
    """#311 final gate r8 #0: the stray line latches the owed reply as
    lost, so _ready no longer waits for it. A retry on every timed-out pop
    then wrote SYSTem:ERRor? 18 times per drain: connect() failed after
    192 s and 54 writes, against 9 s and 2 on main. One pop per drain call
    here (three calls, one of them query_identity()'s)."""
    board = _OneStrayLineThenMute()
    t0 = time.monotonic()
    with pytest.raises(DAQiFiConnectionError):
        _connect(monkeypatch, board)
    took = time.monotonic() - t0
    assert _errq_writes(board) <= 3, _errq_writes(board)
    # Measured on this fake: 12.6 s (main 9.0 s).
    assert took < 16.0, took


def test_fu_e8_late_empty_replies_end_the_drain(monkeypatch):
    """#311 final gate r8 #0, second trigger: every SYSTem:ERRor? reply
    1.05 s late, the queue empty, a recording running. A late reply that
    reads the queue empty must end the drain, and a drain waits at most
    once: before, a verify connect took 64.5 s and 20 pops."""
    board = _Board(sd_logging=True, timed={b"SYSTem:ERRor?": [1.05] * 40})
    t0 = time.monotonic()
    dev, _ = _connect(monkeypatch, board,
                      verify=_verify_reads_its_refusal(IDN))
    took = time.monotonic() - t0
    assert dev.is_connected
    assert _errq_writes(board) <= 4, _errq_writes(board)
    # Measured on this fake: 10.0 s (main 3.9 s, where main does not pop
    # after verify at all).
    assert took < 14.0, took


def _owed_warnings(caplog):
    return sum("probe is owed did not arrive" in r.getMessage()
               for r in caplog.records)


def test_fu_e10_one_owed_pop_is_warned_once_across_later_calls(
        monkeypatch, caplog):
    """#311 final gate r8 #0: a pop reply that never comes stays owed
    through connect() and two stop_session() calls. It is one possibly
    lost board error, so it is said once, not once per drain call."""
    board = _Board(sd_logging=True, timed={b"SYSTem:ERRor?": [999.0] * 40})
    with caplog.at_level("WARNING"):
        dev, _ = _connect(monkeypatch, board)
        assert _owed_warnings(caplog) == 1
        for _ in range(2):
            with pytest.raises(CommandError):
                dev.stop_session()
    assert _owed_warnings(caplog) == 1, [r.getMessage()
                                         for r in caplog.records]


def test_fu_e11_a_second_owed_pop_is_warned_again(monkeypatch, caplog):
    """The once-only rule is per owed pop, not per connection: the first
    reply comes 9 s late (warned, then recorded by a later wait); a later
    pop that is never answered is a second possible loss and is said too."""
    board = _CondButNoInterface(timed={b"SYSTem:ERRor?": [9.0] + [999.0] * 40})
    board.errq.append(-200)
    with caplog.at_level("WARNING"):
        dev, _ = _connect(monkeypatch, board,
                          verify=_verify_reads_its_refusal(IDN))
        assert _owed_warnings(caplog) == 1
        assert dev._comm._outstanding is None       # the 9 s reply landed
        board.sd_logging = True
        for _ in range(2):
            try:
                dev.stop_session()
            except CommandError:
                pass
    assert _owed_warnings(caplog) == 2, [r.getMessage()
                                         for r in caplog.records]


@pytest.mark.parametrize("trigger", ["leftover", "verify"])
def test_fu_e12_a_second_late_pop_is_not_eaten_by_the_echo_setter(
        monkeypatch, caplog, trigger):
    """#311 final gate r9 #0: the drain waits for a late reply once, so a
    second late pop is still owed when open() disables echo. The echo
    setter discarded it unaccounted: the reply stayed owed for the whole
    connection and every later command waited about 6 s first (connect
    18.4 s, each power_up 14.2 s). It now settles the owed reply first."""
    board = _CondButNoInterface(timed={b"SYSTem:ERRor?": [1.05, 1.05]})
    board.errq.append(-200)
    kw = {}
    if trigger == "leftover":
        board.late_once = b"DAQIFI> "
    else:
        kw["verify"] = _verify_reads_its_refusal(IDN)
    with caplog.at_level("WARNING"):
        dev, _ = _connect(monkeypatch, board, **kw)
    assert dev._comm._outstanding is None
    assert "-200" in [e.split(",")[0] for e in dev.probe_errors_cleared]
    for _ in range(2):
        t0 = time.monotonic()
        dev.power_up()                    # must not raise CommandError
        assert time.monotonic() - t0 < 3.0


def test_fu_e13_a_pop_past_an_untellable_reply_is_warned(monkeypatch, caplog):
    """#311 final gate r9 #1: a stray line ahead of the state reply makes
    that reply untellable (_owed_lost). The pop that follows is written
    past it; its reply comes 1.5 s late, so the board has removed the
    older -200 and it is not recorded. That loss was silent: every warning
    was gated on the reply not being lost already."""
    board = _Board(sd_logging=True)
    dev, _ = _connect(monkeypatch, board)
    board.errq.append(-200)
    board.once_after[COND.strip()] = b"stray 1\r\n"
    board.timed[b"SYSTem:ERRor?"] = [1.5]
    with caplog.at_level("WARNING"):
        with pytest.raises(CommandError):
            dev.stop_session()
    assert board.errq == []
    said = [r for r in caplog.records if "may be lost" in r.getMessage()]
    assert len(said) == 1, [r.getMessage() for r in caplog.records]


@pytest.mark.parametrize("make", [_RefusedFirstIdn, _LostFirstRefusal])
def test_fu_e9_a_late_reply_in_the_final_queue_clear_is_warned(
        monkeypatch, caplog, make):
    """#311 final gate r8 #1: connect()'s final queue-clear
    (drain_errors(record=True)) does not wait for a late reply, so a pop
    whose reply comes 1.5 s late is not recorded (the accepted 1.1 s
    limitation). It must not be lost silently."""
    board = make(timed={b"SYSTem:ERRor?": [1.5]})
    board.errq.append(-200)
    with caplog.at_level("WARNING"):
        dev, _ = _connect(monkeypatch, board)
    assert board.errq == []
    said = [r for r in caplog.records
            if "queue-clear sent SYSTem:ERRor? and read no reply"
            in r.getMessage()]
    assert len(said) == 1, [r.getMessage() for r in caplog.records]


class _ScriptedPort:
    """Answers a written line with fixed bytes, all at once."""

    is_open = True

    def __init__(self, replies):
        self.replies, self.buf = replies, b""

    def write(self, data):
        self.buf += self.replies.get(data.strip(), b"")
        return len(data)

    @property
    def in_waiting(self):
        return len(self.buf)

    def read(self, n):
        out, self.buf = self.buf[:n], self.buf[n:]
        return out


def test_fu_e6_a_pop_lost_to_a_stray_line_ahead_of_it_is_warned(
        monkeypatch, caplog):
    """#311 final gate r7 #2: a foreign line arrives ahead of the
    SYSTem:ERRor? reply in the same read. The window is an anomaly and the
    reply cannot be told apart, so the popped entry is lost, as on main;
    it must not be lost silently."""
    iface = SerialInterface("FAKEPORT")
    iface._serial = _ScriptedPort(
        {b"SYSTem:ERRor?": b'stray 1\r\n-200,"Execution error"\r\n'})
    monkeypatch.setattr(iface, "_drain_bounded", lambda t: None)
    iface._proven = True
    with caplog.at_level("WARNING"):
        status, _ = iface._query_window(iface._ERROR_QUERY, REPLY_ERRQ, 1.0)
    assert status == "anomaly"
    assert iface.probe_errors_popped == []
    said = [r for r in caplog.records
            if "can no longer be told apart" in r.getMessage()]
    assert len(said) == 1, [r.getMessage() for r in caplog.records]


def test_fu_e6b_the_drain_warns_once_for_a_pop_lost_to_a_stray_line(
        monkeypatch, caplog):
    """The same loss inside the drain: _anomaly warns, and the drain's own
    exit check must not warn a second time for the same pop (r9 #1)."""
    iface = SerialInterface("FAKEPORT")
    iface._serial = _ScriptedPort(
        {b"SYSTem:ERRor?": b'stray 1\r\n-200,"Execution error"\r\n'})
    monkeypatch.setattr(iface, "_drain_bounded", lambda t: None)
    iface._proven = True
    iface._may_have_errors = True
    with caplog.at_level("WARNING"):
        iface._drain_probe_errors()
    assert iface.probe_errors_popped == []
    said = [r for r in caplog.records if "may be lost" in r.getMessage()]
    assert len(said) == 1, [r.getMessage() for r in caplog.records]


def test_fu_e1_a_pop_is_recorded_though_a_tail_anomaly_follows(monkeypatch):
    """Final gate r4 #1: the SYSTem:ERRor? reply arrives whole, then a
    foreign line lands inside the tail window. The window is an anomaly and
    its line is not returned, but the board has already popped the entry, so
    it must be recorded where the reply was recognised."""
    iface = SerialInterface("FAKEPORT")
    iface._serial = _ScriptedPort(
        {b"SYSTem:ERRor?": b'-200,"Execution error"\r\nstray 1\r\n'})
    monkeypatch.setattr(iface, "_drain_bounded", lambda t: None)
    iface._proven = True
    status, _ = iface._query_window(iface._ERROR_QUERY, REPLY_ERRQ, 1.0)
    assert status == "anomaly"
    assert iface.probe_errors_popped == ['-200,"Execution error"']


def test_fu_e2_drain_errors_record_keeps_pops_made_before_a_failure(
        monkeypatch):
    """Final gate r4 #2: connect()'s own drain_errors() pops an older error,
    then its next write fails. What it already popped must stay on record:
    record=True records each pop as it is made."""
    iface = SerialInterface("FAKEPORT")
    calls = []

    def send_query(cmd, delay=0.0):
        calls.append(cmd)
        if len(calls) == 1:
            return '-200,"Execution error'      # send_query strips quotes
        raise RuntimeError("serial write failed")

    monkeypatch.setattr(iface, "send_query", send_query)
    with pytest.raises(RuntimeError):
        iface.drain_errors(record=True)
    assert iface.probe_errors_popped == ['-200,"Execution error"']
    iface.probe_errors_popped.clear()
    calls.clear()
    with pytest.raises(RuntimeError):
        iface.drain_errors()                    # default: records nothing
    assert iface.probe_errors_popped == []


def test_fu_e3_one_shape_for_a_reply_from_either_pop_path():
    """Final gate r4 #3: send_query strips the closing quote, so
    drain_errors() hands over '-200,"Undefined header' where the probe sees
    the whole reply. Both are recorded in the whole reply's shape."""
    iface = SerialInterface("FAKEPORT")
    iface.record_popped_errors(['-200,"Undefined header',
                                '-200,"Undefined header"',
                                '0,"No error"'])
    assert iface.probe_errors_popped == ['-200,"Undefined header"'] * 2


