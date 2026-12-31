"""A setting does not wait for a reply that never comes (#343)."""

import os
import time
from pathlib import Path

import pytest

from daqifi._internal.comm import SerialInterface
from daqifi._internal.scpi import check_setter_response
from daqifi.exceptions import CommandError


class _Port:
    """Answers each line at once with ``replies[line]``, in the pieces given there."""

    is_open = True
    out_waiting = 0

    def __init__(self, replies, waiting=b""):
        self.replies = replies
        self.pieces = [waiting] if waiting else []
        self.sent = []

    def write(self, data):
        self.sent.append(data)
        self.pieces += self.replies.get(data.decode().strip(), [])
        return len(data)

    @property
    def in_waiting(self):
        return len(self.pieces[0]) if self.pieces else 0

    def read(self, _size):
        return self.pieces.pop(0)


def _interface(replies, waiting=b"", timeout=1.0):
    interface = SerialInterface("unused", timeout=timeout)
    interface._serial = _Port(replies, waiting)
    return interface


def _set(interface):
    start = time.monotonic()
    success, error = interface.send_set_with_error("CONF:X", "0,1")
    return success, error.rstrip('"'), time.monotonic() - start


def test_a_setting_does_not_wait_for_the_timeout():
    interface = _interface({"SYSTem:ERRor?": [b'0,"No error"\r\n']}, timeout=5.0)
    success, _, seconds = _set(interface)
    assert success and seconds < 2
    assert interface._serial.sent == [b"CONF:X 0,1\r", b"SYSTem:ERRor?\r"]


@pytest.mark.parametrize("pieces", [
    [b'-222,"Data out of range"\r\n'],
    [b'-222,"Data ou', b't of range"\r', b"\n"],
    [b'DAQIFI> SYSTem:ERRor?\r\n-222,"Data out of range"\r\nDAQIFI> '],     # echo on
])
def test_a_refusal_is_the_error_of_this_setting(pieces):
    interface = _interface({
        "CONF:X 0,1": [b'**ERROR: -222, "Data out of range"\r\n'], "SYSTem:ERRor?": pieces})
    assert _set(interface)[:2] == (False, '-222,"Data out of range')


def test_bytes_from_before_the_setting_are_not_its_reply():
    interface = _interface({"SYSTem:ERRor?": [b'0,"No error"\r\n']}, waiting=b'-200,"Execution error"\r\n')
    assert _set(interface)[0]


def test_no_reply_is_not_a_success():
    success, error, seconds = _set(_interface({}, timeout=0.2))
    assert (success, error) == (False, "")
    assert seconds >= 0.4       # as long as the two reads before


@pytest.mark.parametrize("part", [b"0", b'0,"No er', b'0,"No error"', b'0,"No er\r\n'])
def test_a_part_of_a_reply_is_not_a_success(part, caplog):
    interface = _interface({"SYSTem:ERRor?": [part]}, timeout=0.1)
    success, error = interface.send_set_with_error("CONF:X", "0,1")
    assert (success, error) == (False, "")
    assert interface.last_reply_raw == part and repr(part) in caplog.text
    with pytest.raises(CommandError):
        check_setter_response(success, error, "set X")


def test_other_commands_still_wait():
    """A power change or a card operation relies on the pause."""
    interface = _interface({"SYSTem:ERRor?": [b'0,"No error"\r\n']}, timeout=0.5)
    start = time.monotonic()
    assert interface.send_command_with_error("SYSTem:POWer:STATe 1")[0]
    assert time.monotonic() - start >= 0.6


@pytest.mark.skipif(os.name == "nt", reason="Windows has no virtual serial ports")
def test_all_inputs_of_a_board_in_a_few_seconds(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parent.parent / "examples"))
    from simulated_board import SimulatedBoard

    from daqifi import NyquistDevice

    with SimulatedBoard() as board:
        device = NyquistDevice.connect(board.port)
        try:
            start = time.monotonic()
            for channel in device.analog_inputs:
                channel.enabled = True
            assert time.monotonic() - start < 10        # it took 20 s
            assert board._enabled == set(range(16))
        finally:
            device.disconnect()
