"""#299: connecting to a board that is already running a session.

A script that dies mid-stream leaves the board streaming. Firmware v3.10.0
then refuses setup commands (-221) until the stream stops, so the next
connect() used to fail or come up half-configured. The policy (coordinator
decision B):

- a USB stream to THIS port is heard as bytes nobody asked for (the port is
  opened exclusively, so nobody else can be reading it): stop it;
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
                                   reply_has_foreign_lines, reply_is_complete)
from daqifi.device import NyquistDevice
from daqifi.exceptions import CommandError

STOP = b"SYSTem:STReam:STOP\r\n"
COND = b"STATus:OPERation:CONDition?\r\n"
IFACE = b"SYSTem:STReam:INTerface?\r\n"
ECHO = b"SYSTem:ECHO -1\r\n"
IDN_LINE = "DAQiFi,Nq1,FAKESERIAL,01-02"
CMD_ERROR = b'**ERROR: -113, "Undefined header"\r\n'
#: Stream filler with no newline and no "DAQiFi" in it.
CHUNK = b"\x08\x01\x10\x02\x18\x03"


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
    """

    def __init__(self, usb_stream=False, sd_logging=False, measuring=None,
                 answers_cond=True, stop_works=True, interface=None,
                 packet_on_write=b"", timeout_on=None,
                 refuses_midsession=False, reply_delay_polls=0,
                 error_on=None, chunk=None, chunk_every=1):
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
        self._polls = 0
        self.written = []
        self.refused = []          # what the firmware would have queued
        self.is_open = True
        self.out_waiting = 0
        self._rx = bytearray()

    # -- what the firmware does with a line --------------------------------
    def _handle(self, line):
        if line == STOP.strip():
            if self.stop_works:
                self.usb_stream = self.sd_logging = self.measuring = False
        elif line == COND.strip():
            if self.answers_cond == "error":
                self._later(CMD_ERROR)
            elif self.answers_cond:
                cond = (16 if self.measuring else 0) | (
                    1024 if self.sd_logging else 0)
                self._later(b"%d\r\n" % cond)
        elif line == IFACE.strip():
            if self.answers_cond:
                self._rx += b"%d\r\n" % self.interface
        elif line == ECHO.strip():
            # Answered during a session since fw#1635; only the builds
            # between fw#1353 and fw#1635 refused it.
            if self.refuses_midsession and (self.measuring or self.sd_logging):
                self.refused.append((line, -221))
        elif line == b"*IDN?":
            self._later(IDN_LINE.encode() + b"\r\n")

    def _later(self, data):
        """A reply, `reply_delay_polls` polls of in_waiting from now."""
        if self.reply_delay_polls:
            self._pending.append([self.reply_delay_polls, data])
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

def test_a_usb_stream_to_this_port_is_stopped_before_anything_else(monkeypatch):
    board = _Board(usb_stream=True)
    iface = _open(monkeypatch, board)
    assert board.written == [STOP, COND, ECHO]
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


def test_a_packet_inside_the_condition_reply_is_a_stream_here(monkeypatch):
    """Review L1: stream bytes can hold a digits-only line. They arrive
    with the reply, so the reply is not trusted and the stream is here."""
    board = _Board(measuring=True, interface=1,
                   packet_on_write=b"\x0a1040\x0a\x12\x05")
    iface = _open(monkeypatch, board)
    assert board.written[:2] == [COND, STOP]
    assert iface.session_stopped_at_open is True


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
    iface.close()
    assert board.written == []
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


def test_stop_running_false_never_stops_and_writes_nothing_into_a_stream(
        monkeypatch):
    board = _Board(usb_stream=True)
    iface = _open(monkeypatch, board, stop_running=False)
    assert board.written == []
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
    assert iface.session_active_at_open is False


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
])
def test_reply_has_foreign_lines(raw, want):
    assert reply_has_foreign_lines(raw, "STATus:OPERation:CONDition?") is want


@pytest.mark.parametrize("raw, want", [
    (b"", False),
    (b"STATus:OPERation:CONDition?\r\n", False),  # the echo, no answer yet
    (b"DAQIFI> ", False),
    (b"1024\r\n", True),
    (CMD_ERROR, True),
    (b"\x12\x05\r\n", True),                     # stream bytes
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
    board.written.clear()
    with pytest.raises(CommandError, match="not confirmed"):
        dev.stop_session()
    assert board.written == [STOP, COND]


def test_connect_stops_a_usb_stream_by_default(monkeypatch):
    board = _Board(usb_stream=True)
    dev, calls = _connect(monkeypatch, board)
    assert board.written[0] == STOP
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
