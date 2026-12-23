"""#299: connecting to a board that is already running a session.

A script that dies mid-stream leaves the board streaming. Firmware v3.10.0
then refuses setup commands (-221) until the stream stops, so the next
connect() used to fail or come up half-configured. The policy (coordinator
decision B):

- a USB stream to THIS port is heard as bytes nobody asked for (the port is
  opened exclusively, so nobody else can be reading it): stop it;
- an SD-only recording or another transport's stream is left alone: the
  session is reported (session_active), the refused setup is skipped, and
  stop_session() ends it when the caller decides to;
- connect(stop_running=True|False) overrides the default.

Every pin here is device-free: a scripted board answers the few commands
open() sends, and the tests read the recorded write log.
"""

import pytest

from daqifi._internal import comm as comm_mod
from daqifi._internal.comm import SerialInterface, parse_oper_condition
from daqifi.device import NyquistDevice
from daqifi.exceptions import CommandError

STOP = b"SYSTem:STReam:STOP\r\n"
COND = b"STATus:OPERation:CONDition?\r\n"
ECHO = b"SYSTem:ECHO -1\r\n"
IDN_LINE = "DAQiFi,Nq1,ABCDEF01,01-02"
#: Stream filler with no newline and no "DAQiFi" in it.
CHUNK = b"\x08\x01\x10\x02\x18\x03"


class _Board:
    """A serial port with a DAQiFi board behind it.

    `usb_stream`: a stream to this port is running, so every poll of
    in_waiting finds more bytes. `sd_logging` / `measuring`: the
    STATus:OPERation:CONDition? bits. `answers_cond=False` is firmware that
    does not answer it; `stop_works=False` a board that ignores STOP.
    """

    def __init__(self, usb_stream=False, sd_logging=False, measuring=None,
                 answers_cond=True, stop_works=True):
        self.usb_stream = usb_stream
        self.sd_logging = sd_logging
        self.measuring = usb_stream if measuring is None else measuring
        self.answers_cond = answers_cond
        self.stop_works = stop_works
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
            if self.answers_cond:
                cond = (16 if self.measuring else 0) | (
                    1024 if self.sd_logging else 0)
                self._rx += b"%d\r\n" % cond
        elif line == ECHO.strip():
            if self.measuring or self.sd_logging:
                self.refused.append((line, -221))
        elif line == b"*IDN?":
            self._rx += IDN_LINE.encode() + b"\r\n"

    # -- the pyserial surface ----------------------------------------------
    def write(self, data):
        data = bytes(data)
        self.written.append(data)
        for line in data.replace(b"\r", b"\n").split(b"\n"):
            if line.strip():
                self._handle(line.strip())
        return len(data)

    @property
    def in_waiting(self):
        if self.usb_stream:
            self._rx += CHUNK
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
    assert board.written == [COND]      # no STOP, and no refused ECHO
    assert board.sd_logging is True
    assert iface.session_stopped_at_open is False
    assert iface.session_active_at_open is True
    assert iface.session_condition_at_open == 1024
    assert iface.echo_disable_skipped is True
    assert board.refused == []


def test_a_stream_to_another_transport_is_left_running(monkeypatch):
    # Measuring, but nothing arrives here: the stream goes to WiFi or SD.
    board = _Board(measuring=True)
    iface = _open(monkeypatch, board)
    assert STOP not in board.written
    assert iface.session_active_at_open is True
    assert iface.session_condition_at_open == 16


def test_stop_running_true_stops_even_a_quiet_recording(monkeypatch):
    board = _Board(sd_logging=True)
    iface = _open(monkeypatch, board, stop_running=True)
    assert board.written == [STOP, COND, ECHO]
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
    board = _Board(sd_logging=True)
    iface = _open(monkeypatch, board)
    assert iface.session_active_at_open is True
    iface.close()
    board2 = _Board()
    monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: board2)
    assert iface.open() is True
    assert iface.session_active_at_open is False
    assert iface.session_condition_at_open == 0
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


# =================================================================== device

def _connect(monkeypatch, board, **kw):
    monkeypatch.setattr(comm_mod.serial, "Serial", lambda *a, **k: board)
    calls = []
    monkeypatch.setattr(NyquistDevice, "refresh_metadata",
                        lambda self, timeout=2.0: calls.append(timeout))
    dev = NyquistDevice.connect("FAKEPORT", **kw)
    return dev, calls


def test_connect_reports_a_recording_and_skips_the_refused_setup(monkeypatch):
    board = _Board(sd_logging=True)
    dev, calls = _connect(monkeypatch, board)
    assert dev.is_connected
    assert dev.session_active is True
    assert dev.session_condition == 1024
    assert dev.session_stopped_at_connect is False
    assert calls == []                  # SYSInfoPB? would be refused
    assert isinstance(dev.last_metadata_refresh_error, CommandError)
    assert board.refused == []
    assert dev._device_info["idn"] == IDN_LINE


def test_stop_session_ends_it_and_finishes_the_setup(monkeypatch):
    board = _Board(sd_logging=True)
    dev, calls = _connect(monkeypatch, board)
    board.written.clear()
    dev.stop_session()
    assert board.written == [STOP, ECHO, COND]
    assert board.sd_logging is False
    assert dev.session_active is False
    assert dev.session_condition == 0
    assert calls == [2.0]
    assert dev.last_metadata_refresh_error is None


def test_stop_session_raises_when_the_board_keeps_running(monkeypatch):
    board = _Board(sd_logging=True, stop_works=False)
    dev, _ = _connect(monkeypatch, board)
    with pytest.raises(CommandError, match="still reports a session"):
        dev.stop_session()
    assert dev.session_active is True
    assert dev.session_condition == 1024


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


@pytest.mark.parametrize("bad", [0, 1, "yes"])
def test_stop_running_must_be_none_or_a_bool(monkeypatch, bad):
    opened = []
    monkeypatch.setattr(comm_mod.serial, "Serial",
                        lambda *a, **k: opened.append(1))
    with pytest.raises(TypeError):
        NyquistDevice.connect("FAKEPORT", stop_running=bad)
    assert opened == []
