"""#299: connecting to a board that is already running a session.

A script that dies mid-stream leaves the board streaming. Firmware v3.10.0
then refuses setup commands (-221) until the stream stops, so the next
connect() used to fail or come up half-configured. The policy (coordinator
decision B):

- a USB stream to THIS port is found from stream-safe state only (bit 4 of
  STATus:OPERation:CONDition? with SYSTem:STReam:INTerface? at USB or
  USB+SD), read in-band while the stream pours in: stop it. Bytes never
  decide a STOP (r3); a state that cannot be read is UNKNOWN and is stopped
  only by stop_running=True;
- an SD-only recording or another transport's stream is left alone: the
  session is reported (session_active), the echo setter and the metadata
  query run as usual (firmware answers both mid-session, fw#1635), and
  stop_session() ends it when the caller decides to;
- connect(stop_running=True|False) overrides the default.

Every pin here is device-free: a scripted board answers the few commands
open() sends, and the tests read the recorded write log.
"""

import pytest

from daqifi._internal import comm as comm_mod
from daqifi._internal.comm import (SerialInterface, parse_oper_condition,
                                   reply_has_foreign_lines, reply_int_candidates,
                                   reply_is_complete)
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
    the *IDN? reply's own delay. `answers_cond="error"` / `"error2"`: the
    query is unknown, so a SCPI error is printed and queued (`errq`).
    """

    def __init__(self, usb_stream=False, sd_logging=False, measuring=None,
                 answers_cond=True, stop_works=True, interface=None,
                 packet_on_write=b"", timeout_on=None,
                 refuses_midsession=False, reply_delay_polls=0,
                 error_on=None, chunk=None, chunk_every=1, echo=False,
                 prompt=b"", split=None, stop_hold_polls=0,
                 packet_after=None, idn_delay_polls=0):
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
        self.idn_delay_polls = idn_delay_polls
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

def test_a_usb_stream_to_this_port_is_read_in_band_then_stopped(monkeypatch):
    """r3 redesign: the stream decides nothing by its bytes. The state is
    read in-band: each noisy read is asked twice and must agree (bit 4,
    then the USB interface), and only then is the STOP sent."""
    board = _Board(usb_stream=True)
    iface = _open(monkeypatch, board)
    assert board.written == [COND, COND, IFACE, IFACE, STOP, COND, ECHO]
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
    assert board.written == [COND, ECHO]   # no STOP; ECHO is answered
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
    assert board.written == [COND, IFACE, ECHO]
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
    """Review L1, r3 redesign: stream bytes can hold a digits-only line.
    Two candidates in every read never agree on one value, so the state is
    UNKNOWN: bytes alone never STOP by default, and the setup that would
    write into the stream is skipped."""
    board = _Board(measuring=True, interface=1,
                   packet_on_write=b"\x0a1040\x0a\x12\x05")
    iface = _open(monkeypatch, board)
    assert STOP not in board.written
    assert set(board.written) == {COND}
    assert iface.session_condition_at_open is None
    assert iface.session_streaming_here_at_open is None
    assert iface.session_stream_pouring_at_open is True
    assert iface.echo_disable_skipped is True


def test_an_unknown_state_is_stopped_by_an_explicit_true(monkeypatch):
    board = _Board(measuring=True, interface=1,
                   packet_on_write=b"\x0a1040\x0a\x12\x05")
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
    board = _Board(usb_stream=True)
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
    """r3 redesign: the state is read with the two stream-safe queries,
    each asked twice because the read is noisy; nothing else is written."""
    board = _Board(usb_stream=True)
    iface = _open(monkeypatch, board, stop_running=False)
    assert board.written == [COND, COND, IFACE, IFACE]
    assert board.usb_stream is True
    assert iface.session_active_at_open is True
    assert iface.session_streaming_here_at_open is True
    assert iface.echo_disable_skipped is True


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
    board = _Board(usb_stream=True)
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


@pytest.mark.parametrize("raw, want", [
    (b'**ERROR: -113, "Undefined header"\r\n', False),       # re-gate #1
    (b'-113,"Undefined header"\r\n', False),
    (b"1040\r\n", False),
    (b"STATus:OPERation:CONDition?\r\n16\r\nDAQIFI> ", False),
    (b"DAQiFi> 0\r\n", False),
    (b"", False),
    (None, False),
    (b"\x0a1040\x0a\x12\x05", True),           # protobuf around a digit line
    (b"16\r\n1.25,3.5,7\r\n", True),           # a CSV row
    (b'{"ts": 1}\r\n', True),                    # a JSON row
    (b"-221\r\n", False),                         # an error reply
    (b"-1.25,3.5\r\n", True),                     # a CSV row
    ("16\n\u00b2", True),                         # a non-ASCII digit
    (b"\x03\x1c16\r\n", True),       # a reply behind stream bytes is noisy
])
def test_reply_has_foreign_lines(raw, want):
    assert reply_has_foreign_lines(raw, "STATus:OPERation:CONDition?") is want


@pytest.mark.parametrize("raw, want", [
    (b"", False),
    (b"STATus:OPERation:CONDition?\r\n", False),  # the echo, no answer yet
    (b"DAQIFI> ", False),
    (b"1024\r\n", True),
    (CMD_ERROR, True),
    (b"\x12\x05\r\n", False),         # stream bytes complete nothing (r3)
    (b"\x12\x0516\r\n", False),       # glued to bytes that are no frame (r5)
    (CHUNK + b"16\r\n", True),         # a reply right after a frame (r5)
    (b"1", False),                     # a fragment (r3 #0)
    (b"STATus:", False),               # half an echo (r3 #0)
    (CMD_ERROR_PLAIN, True),           # r3 #1
])
def test_reply_is_complete(raw, want):
    assert reply_is_complete(raw, "STATus:OPERation:CONDition?") is want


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
    assert board.written[:5] == [COND, COND, IFACE, IFACE, STOP]
    assert dev.session_stopped_at_connect is True
    assert dev.session_active is False
    assert calls == [2.0]


def test_connect_with_stop_running_false_finds_the_idn_inside_the_stream(
        monkeypatch):
    board = _Board(usb_stream=True)
    dev, calls = _connect(monkeypatch, board, stop_running=False)
    assert STOP not in board.written
    assert dev.session_active is True
    assert dev._device_info["idn"] == IDN_LINE
    assert calls == []


def test_a_sample_is_never_taken_for_the_identity(monkeypatch):
    """Re-gate #5: a CSV row arrives before the *IDN? reply; connect waits
    for the identity line itself."""
    # A ~5 Hz CSV stream: a row every 20 polls, the reply 30 polls late,
    # so a quiet gap follows the row before the identity arrives.
    board = _Board(usb_stream=True, chunk=b"12.500,1.25,3.50\r\n",
                   chunk_every=20, reply_delay_polls=30)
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
    is found inside it, never taken from a CSV row, and nothing is set up."""
    board = _Board(measuring=True, interface=0, stop_works=False,
                   packet_after={b"*IDN?": b"12.500,1.25,3.50\r\n"},
                   idn_delay_polls=30)
    dev, calls = _connect(monkeypatch, board)
    assert dev._device_info["idn"] == IDN_LINE
    assert dev.session_active is True
    assert ECHO not in board.written
    assert calls == []


def test_r3_6_a_binary_frame_holding_daqifi_is_not_the_identity(monkeypatch):
    """r3 #6: a protobuf frame whose samples spell `DAQiFi,\\n`."""
    frame = bytes.fromhex("1908c6ecd8e30412084441516946692c0a2a020000aa0202ffff")
    board = _Board(usb_stream=True, chunk=frame, reply_delay_polls=5)
    dev, _ = _connect(monkeypatch, board, stop_running=False)
    assert dev._device_info["idn"] == IDN_LINE
    assert dev.session_active is True      # read in-band, behind binary


def test_r3_7_an_echo_failure_does_not_hide_a_confirmed_stop(monkeypatch):
    board = _Board(sd_logging=True)
    dev, _ = _connect(monkeypatch, board)
    board.error_on = ECHO
    dev.stop_session()
    assert dev.session_active is False
    assert dev.session_condition == 0
    assert dev._comm.last_echo_error is not None


@pytest.mark.parametrize("raw, want", [
    (b"16\r\n", [16]),
    (b"\x03\x1c16\r\n", []),            # glued to bytes that are no frame (r5)
    (CHUNK + b"16\r\n" + CHUNK, [16]),   # between two frames (r5)
    (b"12.500,1.25\r\n", []),           # a CSV row is not a candidate
    (b"x16\r\n", []),                   # printable before the digits
    (b"1", []),                         # unterminated
    (b"  5678\r\n", [5678]),
    (b"DAQiFi> 0\r\n", [0]),
    (b"daqifi> 7\r\n", [7]),
    ("\u00b2\r\n", []),                 # a non-ASCII digit is no number
])
def test_reply_int_candidates(raw, want):
    assert reply_int_candidates(raw, "STATus:OPERation:CONDition?") == want


# ================================ round-4 gate: real frames (#299 r5)
#
# The firmware writes stream data and SCPI replies through the same
# all-or-nothing, mutex-guarded UsbCdc_WriteToBuffer, so a reply lands
# between whole stream writes (V). Each write is assumed to hold whole
# DaqifiOutMessage frames (I; the hardware run is its check). These boards
# send real frames and put each reply right after one.

import random
import time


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


@pytest.fixture
def short_listen(monkeypatch):
    # The listen windows only mark the port noisy; shortening them changes
    # nothing the reads decide and keeps the paced runs short.
    monkeypatch.setattr(SerialInterface, "SESSION_PROBE_WINDOW_S", 0.1)


@pytest.mark.parametrize("mask", [False, True], ids=["plain", "field76"])
@pytest.mark.parametrize("rate", [20_000, 400_000, 800_000])
def test_r4_default_connect_stops_a_real_usb_stream_at_any_rate(
        monkeypatch, short_listen, rate, mask):
    """Round-4 finding: on real frames the old in-band parse took a frame's
    digit tail for candidates, the state read UNKNOWN, and the default
    stopped 3/5 at 20 kB/s down to 0/5 at 800 kB/s. Frame-aware, it reads
    the state and stops 5/5 at every rate."""
    results = []
    for seed in range(5):
        board = _PacedBoard(rate, seed, usb_stream=True, mask=mask)
        dev, _ = _connect(monkeypatch, board)
        results.append((STOP in board.written,
                        dev._comm.session_streaming_here_at_open,
                        dev.session_stopped_at_connect,
                        dev.session_condition))
        dev._comm.close()
    assert results == [(True, False, True, 0)] * 5, results


def test_r4_an_sd_only_recording_with_no_bytes_is_left_running(
        monkeypatch, short_listen):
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
def test_r5_usb_plus_sd_reads_1040_not_a_glued_value(monkeypatch, code):
    frame = pb_frame([1200, 1500, 1600, 1700, 1800, 1900, 2000, code])
    board = _Board(usb_stream=True, sd_logging=True, interface=3,
                   chunk=frame, chunk_every=3, reply_delay_polls=3)
    iface = _open(monkeypatch, board, stop_running=False)
    assert iface.session_condition_at_open == 1040
    assert iface.session_streaming_here_at_open is True


def test_r5_an_ignored_stop_is_not_confirmed_idle_by_a_frame_tail(
        monkeypatch):
    """stop_session(): a board that ignores STOP keeps streaming frames
    ending in '5'; 16 must not read as 516 and be taken for idle."""
    frame = pb_frame([1200, 1500, 1600, 1700, 1800, 1900, 2000, 3400])
    board = _Board(usb_stream=True, chunk=frame, chunk_every=3,
                   reply_delay_polls=3, stop_works=False)
    dev, _ = _connect(monkeypatch, board, stop_running=False)
    with pytest.raises(CommandError, match="still reports a session"):
        dev.stop_session()
    assert dev.session_condition == 16
    assert dev.session_active is True


def test_r5_digits_and_daqifi_inside_a_frame_are_never_a_reply(monkeypatch):
    """A frame whose packed samples spell a digit line and a whole identity
    line: neither is a candidate, and neither is the identity."""
    inside = b"\r\n1040\r\nDAQiFi,Nq9,EVIL,99-99\r\n7\r\n"
    frame = pb_frame(codes_for_bytes(inside))
    assert reply_int_candidates(frame + b"16\r\n" + frame,
                                "STATus:OPERation:CONDition?") == [16]
    assert reply_int_candidates(frame + frame,
                                "STATus:OPERation:CONDition?") == []
    board = _Board(usb_stream=True, chunk=frame, chunk_every=2,
                   reply_delay_polls=4)
    dev, _ = _connect(monkeypatch, board, stop_running=False)
    assert dev._device_info["idn"] == IDN_LINE
    assert dev.session_condition == 16
    assert dev.session_active is True


def test_r5_a_reply_between_frames_is_read(monkeypatch):
    for raw, want in [(CHUNK + b"16\r\n" + CHUNK, [16]),
                      (CHUNK + b"0\r\nDAQIFI> " + CHUNK, [0]),
                      (CHUNK + b"STATus:OPERation:CONDition?\r\n1024\r\n"
                       + CHUNK[:5], [1024]),   # echo, then a cut frame
                      (CHUNK[3:] + b"16\r\n", [])]:  # behind a cut frame
        assert reply_int_candidates(
            raw, "STATus:OPERation:CONDition?") == want, raw


def test_r5_a_csv_usb_stream_is_read_and_stopped(monkeypatch):
    """A CSV stream: rows hold commas, so none is a candidate; the reply
    line between rows is read and the stream to this port is stopped."""
    board = _Board(usb_stream=True, chunk=b"1040,16,3.50\r\n",
                   chunk_every=2, reply_delay_polls=3)
    dev, _ = _connect(monkeypatch, board)
    assert STOP in board.written
    assert dev.session_stopped_at_connect is True
    assert dev.session_condition == 0


@pytest.mark.parametrize("board_kw", [
    dict(usb_stream=True, answers_cond="error"),
    dict(usb_stream=True, answers_cond="error2"),
], ids=["ERROR", "plain-ERROR"])
def test_r5_a_refused_probe_on_a_noisy_port_leaves_no_error(
        monkeypatch, board_kw):
    """An error line in a noisy read is a refusal too: it is popped, so a
    stream does not leave six -113s queued."""
    board = _Board(**board_kw)
    _open(monkeypatch, board)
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
    board = _CondButNoInterface(usb_stream=True)
    iface = _open(monkeypatch, board)
    assert board.errq == []
    assert iface.session_condition_at_open == 16
    assert iface.session_streaming_here_at_open is None   # unknown
    assert STOP not in board.written


def test_r5_session_active_is_unknown_not_false_when_unread(monkeypatch):
    """A pouring port whose state cannot be read: session_active is None
    (unknown), never False."""
    board = _Board(usb_stream=True, answers_cond=False)
    dev, _ = _connect(monkeypatch, board)
    assert dev.session_condition is None
    assert dev.session_active is None
    assert dev._comm.session_stream_pouring_at_open is True
    assert STOP not in board.written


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
        monkeypatch, short_listen, start_code):
    board = _PatternBoard(start_code, usb_stream=True)
    dev, _ = _connect(monkeypatch, board)        # must not raise
    assert STOP in board.written
    assert dev._comm.session_streaming_here_at_open is False
    assert dev.session_stopped_at_connect is True
    assert dev.session_condition == 0
    assert dev.session_active is False
    assert board.usb_stream is False


def test_r5_an_unreadable_pouring_port_raises_with_the_stream_named(
        monkeypatch):
    """State unknown and no identity found inside the stream: connect()
    raises, says a stream may still be running, and carries what it found,
    rather than leaving only an error and a stream the caller cannot see."""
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
    assert STOP not in board.written
    assert board.is_open is False                 # the port is released



# ======================================== r5: one pin per reader rule

from daqifi._internal.comm import _InBandReader, _decodes_as_frame

Q = "STATus:OPERation:CONDition?"


def test_r5_a_wrong_wire_type_is_not_a_frame():
    """Text the decoder would otherwise swallow: CR is field 1 as fixed32,
    but field 1 is a varint, so protobuf files it as an unknown entry under
    a number the descriptor defines."""
    assert _decodes_as_frame(b"\r\n\x00\x00\x00") is False
    assert _decodes_as_frame(b"\x08\x01\r1234") is False
    assert _decodes_as_frame(CHUNK[1:]) is True


def test_r5_a_reply_glued_to_a_wire_type_mismatch_is_not_read():
    """Bytes that start like a frame (0x08) but put field 1 as fixed32 are
    not a frame; they stay text, and the run they dirty gives nothing, so
    the 5 after them is never read as a reply."""
    raw = CHUNK + b"\x07\x08\x01\r1234" + b"5\r\n" + CHUNK
    assert reply_int_candidates(raw, Q) == []


def test_r5_a_frame_must_start_with_the_timestamp_tag():
    msg = DaqifiOutMessage()
    msg.analog_in_data.extend([1, 2, 3])        # no field 1
    body = msg.SerializeToString()
    assert body[0] != 0x08
    assert _decodes_as_frame(body) is False


@pytest.mark.parametrize("tail", [
    mask_field(0xFE),                            # fw#1346, field 76
    b"\xc0\x0c\x07",                            # an invented field 200
    b"\xc2\x0c\x03abc",                          # field 200, length-delimited
], ids=["field76", "field200-varint", "field200-bytes"])
def test_r5_a_field_this_proto_does_not_define_is_still_a_frame(tail):
    """Forward compatibility: a new stream field leaves the frame a frame,
    so the reply right after it is read."""
    frame = pb_frame([1200, 1500, 1600, 3400], raw_tail=tail)
    assert _decodes_as_frame(frame[1:]) is True
    assert reply_int_candidates(frame + b"16\r\n" + frame, Q) == [16]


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


def test_r5_text_that_decodes_never_splits_a_line():
    """'0' then 24 x '0a' is a well-formed DaqifiOutMessage made only of
    text bytes (field 6 = 97, repeated). It is not a stream frame (no 0x08
    tag, no non-text byte), so it stays text and the line around it is not
    cut into a false reply."""
    text_frame = b"0" + b"0a" * 24
    assert len(DaqifiOutMessage.FromString(text_frame[1:]).digital_data_ts) == 24
    assert _decodes_as_frame(text_frame[1:]) is False
    assert reply_int_candidates(b"x," + text_frame + b"16\r\n", Q) == []


def test_r5_a_line_the_read_began_inside_is_not_whole():
    reader = _InBandReader(Q, synced=False).feed(b"77\r\n16\r\n").finish()
    assert reader.candidates() == [16]
    assert reader.foreign is True


def test_r5_two_values_in_one_read_decide_nothing(monkeypatch):
    class Stale(_Board):
        def _handle(self, line):
            if line == COND.strip():
                self._line = line
                self._later(b"0\r\n16\r\n")
                return
            super()._handle(line)
    board = Stale(sd_logging=True)
    iface = _open(monkeypatch, board)
    assert iface.session_condition_at_open is None


def test_r5_the_listen_window_began_inside_a_line(monkeypatch):
    """What the listen heard began mid-row ("77", the rest of the row in
    the next read): that row is not a reply, so one more read is not
    needed to outvote it."""
    board = _Board(sd_logging=True, packet_after={COND.strip(): b"\r\n"})
    board.late_once = b"77"               # arrives in the listen window
    iface = _open(monkeypatch, board)
    assert iface.session_condition_at_open == 1024
    assert board.written == [COND, COND, ECHO]


class _CutReads(_Board):
    """A stream of whole frame writes that the HOST read cuts: each read
    ends one byte before a frame's end, and that byte ('5') arrives first
    in the next read, right before the next reply. The first frame starts
    in the listen window."""

    def __init__(self, frame, **kw):
        super().__init__(reply_delay_polls=1, **kw)
        self.frame = frame
        self.late_once = frame[:-1]
        self.cut = True

    def write(self, data):
        if self.cut:                      # the rest of the cut frame
            self._rx += self.frame[-1:]
            self.cut = False
        return super().write(data)

    def _queue(self, data, delay):
        if self.measuring:                # a frame the next read cuts
            data += self.frame[:-1]
            self.cut = True
        super()._queue(data, delay)


def test_r5_a_frame_cut_between_two_reads_is_rejoined(monkeypatch):
    """Carried over, the cut frame is skipped whole, so its last byte never
    glues onto the reply: 16 never reads as 516 (which looks idle)."""
    frame = pb_frame([1200, 1500, 1600, 1700, 1800, 1900, 2000, 3400])
    assert frame[-1:] == b"5"
    board = _CutReads(frame, measuring=True, interface=0)
    iface = _open(monkeypatch, board)
    assert STOP in board.written
    assert iface.session_stopped_at_open is True
    assert iface.session_condition_at_open == 0


@pytest.mark.parametrize("decoy", [
    b"\x12\x05\r\nDAQiFi,Nq9,EVIL,99-99\r\n",   # in a run with no frame shape
    b"DAQiFi,partial\r\n",                      # too few fields
], ids=["dirty-run", "short"])
def test_r5_only_a_whole_clean_identity_is_taken(monkeypatch, decoy):
    board = _Board(usb_stream=True, packet_after={b"*IDN?": decoy},
                   idn_delay_polls=20)
    dev, _ = _connect(monkeypatch, board, stop_running=False)
    assert dev._device_info["idn"] == IDN_LINE


def test_r5_a_reply_at_the_end_of_the_bytes_is_not_waited_past(monkeypatch):
    """1024 reads as a frame claim ('1' = length 49), so its bytes wait on
    49 more that never come. Judged as if the read ended now, the reply
    ends the wait instead of the 1 s cap."""
    board = _Board(sd_logging=True)
    iface = _open(monkeypatch, board)
    start = time.monotonic()
    value, _, _ = iface._read_state(Q, 0xFFFF, False)
    assert value == 1024
    assert time.monotonic() - start < 0.6


def test_r5_an_identity_inside_an_invalid_frame_is_not_taken(monkeypatch):
    """The disclosed residual, on the most realistic input: 14 channels
    whose small codes spell a whole identity line, in a frame that fails
    validation (a field-1 wire-type mismatch after the samples). The frame
    becomes text, but its own 0x08 tag, before the samples, dirties the
    run first, so the line is never taken."""
    inside = b"DAQiFi,Nq9,EVIL,99\r\n"
    bad = pb_frame(codes_for_bytes(inside), raw_tail=b"\x0d\x00\x00\x00\x00")
    assert _decodes_as_frame(bad[1:]) is False
    board = _Board(usb_stream=True, chunk=CHUNK, idn_delay_polls=20,
                   packet_after={b"*IDN?": bad})
    dev, _ = _connect(monkeypatch, board, stop_running=False)
    assert dev._device_info["idn"] == IDN_LINE
