"""NyquistDevice.sd_list_files() raises for the device's refusal instead of
returning it as file names (#301).

Firmware v3.10.0 refuses SD:LIST? at once in standby, with SD storage off, or
while the card is busy: it pushes -200, which writes an ``**ERROR`` line, and
sends no end-of-listing marker. With no card it writes
``Error !! No SD Card Detected`` first (SCPI_StorageSDListDir).
"""
import pytest

from daqifi.device import NyquistDevice
from daqifi.exceptions import (
    SdCardListIncompleteException,
    SdCardNotPresentException,
    SdCardOperationException,
)

REFUSED = b'**ERROR: -200, "Execution error"\r\n'
NO_CARD = b"\r\nError !! No SD Card Detected\r\n" + REFUSED


class _Board:
    """Answers every command with ``reply``, through the real send_command."""

    def __init__(self, reply):
        self.reply, self.buf = reply, b""
        self.is_open, self.timeout, self.out_waiting = True, 0.1, 0

    def write(self, data):
        self.buf += self.reply
        return len(data)

    @property
    def in_waiting(self):
        return len(self.buf)

    def read(self, n=1):
        out, self.buf = self.buf, b""
        return out

    def flush(self):
        pass

    def reset_input_buffer(self):
        self.buf = b""


def _list(reply):
    device = NyquistDevice("COM41")
    device._comm._serial = _Board(reply)
    device._comm.is_open = lambda: True
    return device, device.sd_list_files


def test_a_refusal_raises_with_the_devices_error() -> None:
    device, list_files = _list(REFUSED)
    with pytest.raises(SdCardOperationException) as e:
        list_files()
    assert type(e.value) is SdCardOperationException
    assert e.value.last_scpi_error == '**ERROR: -200, "Execution error"'
    assert device.sd_get_file_size('**ERROR: -200, "Execution error"') == 0


def test_no_card_raises_not_present() -> None:
    _, list_files = _list(NO_CARD)
    with pytest.raises(SdCardNotPresentException):
        list_files()


def test_an_error_line_beside_files_is_not_a_file() -> None:
    device, list_files = _list(
        b"DAQiFi/exp.csv 15001\r\n" + REFUSED + b"__END_OF_LIST__ OK\r\n"
    )
    assert list_files() == ["DAQiFi/exp.csv"]
    assert device.sd_get_file_size("DAQiFi/exp.csv") == 15001


def test_a_file_whose_name_starts_with_error_is_kept() -> None:
    _, list_files = _list(b"DAQiFi/error_log.csv 12\r\n__END_OF_LIST__ OK\r\n")
    assert list_files() == ["DAQiFi/error_log.csv"]


def test_an_empty_listing_is_still_empty() -> None:
    _, list_files = _list(b"__END_OF_LIST__ OK\r\n")
    assert list_files() == []


def test_a_listing_marked_incomplete_still_raises() -> None:
    _, list_files = _list(b"DAQiFi/exp.csv 15001\r\n__END_OF_LIST__ INCOMPLETE\r\n")
    with pytest.raises(SdCardListIncompleteException):
        list_files()
