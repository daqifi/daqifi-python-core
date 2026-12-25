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
    """Answers each command with the next of ``replies`` (the last one
    repeats), through the real send_command. As in libscpi, an ``**ERROR``
    line in a reply also queues that error, and ``SYSTem:ERRor?`` pops it."""

    def __init__(self, *replies):
        self.replies, self.buf, self.queue, self.written = list(replies), b"", [], []
        self.is_open, self.timeout, self.out_waiting = True, 0.1, 0

    def write(self, data):
        for command in bytes(data).decode("ascii").splitlines():
            self.written.append(command)
            if command.startswith("SYSTem:ERRor?"):
                self.buf += (self.queue.pop(0) if self.queue else b'0,"No error"') + b"\r\n"
                continue
            reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
            self.queue += [ln.split(b"**ERROR: ", 1)[1] for ln in reply.splitlines()
                           if ln.startswith(b"**ERROR: ")]
            self.buf += reply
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


def _list(*replies):
    device = NyquistDevice("COM41")
    device._comm._serial = _Board(*replies)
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


@pytest.mark.parametrize("reply", [
    b"DAQiFi/a.bin 3\r\nDAQiFi/b.bin 4\r\n" + REFUSED,
    b"DAQiFi/a.bin 3\r\n" + REFUSED + b"__END_OF_LIST__ OK\r\n",
    REFUSED + b"__END_OF_LIST__ OK\r\n",
    b"DAQiFi/a.bin 3\r\nError !! No SD Card Detected\r\n__END_OF_LIST__ OK\r\n",
], ids=["aborted after files", "beside files and a marker", "beside a marker", "status text"])
def test_an_error_line_anywhere_raises(reply) -> None:
    """A listing the device aborted is files then its error, with no marker;
    it is not the whole card, so it does not read as a clean listing."""
    device, list_files = _list(reply)
    with pytest.raises(SdCardOperationException):
        list_files()
    assert device.sd_get_file_size("DAQiFi/a.bin") == 0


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


def test_a_missing_directory_still_raises_list_incomplete() -> None:
    """The firmware writes the FAILED marker with "Failed to open
    directory"; callers catching SdCardListIncompleteException (#188) still
    catch it."""
    _, list_files = _list(
        b"[Error:4]Failed to open directory [DAQiFi]\r\n\r\n__END_OF_LIST__ FAILED\r\n"
    )
    with pytest.raises(SdCardListIncompleteException):
        list_files()


@pytest.mark.parametrize("refusal", [NO_CARD, REFUSED], ids=["no card", "refused"])
def test_a_refusal_drops_the_earlier_listings_sizes(refusal) -> None:
    device, list_files = _list(b"DAQiFi/log.bin 3\r\n__END_OF_LIST__ OK\r\n", refusal)
    assert list_files() == ["DAQiFi/log.bin"]
    assert device.sd_get_file_size("DAQiFi/log.bin") == 3
    with pytest.raises(SdCardOperationException):
        list_files()
    assert device.sd_get_file_size("DAQiFi/log.bin") == 0


@pytest.mark.parametrize("refusal", [NO_CARD, REFUSED], ids=["no card", "refused"])
def test_a_refusal_pops_its_queued_error(refusal) -> None:
    """The next setter's SYSTem:ERRor? must not read the listing's -200 as
    its own: after a refusal, sd_enable(True) succeeds."""
    device, list_files = _list(refusal, b"")
    with pytest.raises(SdCardOperationException):
        list_files()
    assert device._comm._serial.queue == []
    device.sd_enable(True)


def test_an_earlier_unread_error_is_kept_not_swallowed(caplog) -> None:
    """Popping the queue after a refusal must not lose an error an earlier
    command queued and the caller has not read (firmware v3.9.0+ queues a
    missing-file GET's -256 without writing it): it goes on the exception
    and the log."""
    device, list_files = _list(REFUSED, b"")
    device._comm._serial.queue = [b'-256,"File name not found"']
    with caplog.at_level("WARNING", logger="daqifi.device"):
        with pytest.raises(SdCardOperationException) as e:
            list_files()
    assert '-256,"File name not found' in str(e.value)  # drain_errors strips the end quote
    assert e.value.last_scpi_error == '**ERROR: -200, "Execution error"'
    assert caplog.messages == [
        "sd_list_files: errors of earlier commands popped from the device's "
        'error queue: -256,"File name not found'
    ]
    assert device._comm._serial.queue == []


def test_the_listings_own_error_is_not_reported_as_earlier(caplog) -> None:
    _, list_files = _list(REFUSED, b"")
    with caplog.at_level("WARNING", logger="daqifi.device"):
        with pytest.raises(SdCardOperationException) as e:
            list_files()
    assert "also popped" not in str(e.value)
    assert caplog.text == ""


# --- A "<path> <size>" row is a file, whatever its name contains (#301 r5) --

import importlib.util
import os

from daqifi.sdcard import (
    _is_file_row,
    check_sd_card_listing,
    throw_if_sd_card_reported_error,
)

_spec287 = importlib.util.spec_from_file_location(
    "_sd_by_path_287_for_301",
    os.path.join(os.path.dirname(__file__), "test_sd_download_by_path_287.py"),
)
_t287 = importlib.util.module_from_spec(_spec287)
_spec287.loader.exec_module(_t287)

PHRASE_NAMES = [
    "DAQiFi/no sd card detected.txt",
    "DAQiFi/Failed to open directory notes.txt",
    "DAQiFi/Error !! notes.txt",
]


@pytest.mark.parametrize("name", PHRASE_NAMES + ["Error !! notes.txt"])
def test_a_name_holding_a_device_phrase_is_listed_nyquist(name) -> None:
    _, list_files = _list(f"{name} 12\r\nDAQiFi/a.bin 3\r\n__END_OF_LIST__ OK\r\n".encode())
    assert list_files() == [name, "DAQiFi/a.bin"]


@pytest.mark.parametrize("name", PHRASE_NAMES)
def test_a_name_holding_a_device_phrase_is_listed_streaming(name) -> None:
    device, _ = _t287._device(files={name: b"x" * 12, "DAQiFi/b.csv": b"yyy"})
    try:
        assert [f.path for f in device.get_sd_card_files()] == [name, "DAQiFi/b.csv"]
    finally:
        device.disconnect()


@pytest.mark.parametrize("reply", [
    b"\r\n[Error:4]Failed to open directory [DAQiFi]\r\n",
    b"\r\n[Error:4]Failed to open directory [DAQiFi/run 5]\r\n",
    b"\r\nError !! Please Enabled SD Card\r\n" + REFUSED,
    b"\r\nError !! No SD Card Detected\r\n",
], ids=["directory", "directory ending in a number", "SD off", "no card, no queue line"])
def test_a_bare_device_line_still_raises(reply) -> None:
    _, list_files = _list(reply)
    with pytest.raises(SdCardOperationException):
        list_files()


@pytest.mark.parametrize("line", [
    "**ERROR: -200, 5",
    "ERROR: -200, 5",
    '**ERROR: -200, "Execution error" 5',
    "[Error:4]Failed to open directory [DAQiFi]",
    "[Error:4]Failed to open directory [DAQiFi/run 5]",
    "Error !! No SD Card Detected",
])
def test_a_device_line_is_not_a_file_row(line) -> None:
    assert not _is_file_row(line)


@pytest.mark.parametrize("line", [
    "DAQiFi/no sd card detected.txt 12",
    "DAQiFi/Failed to open directory notes.txt 12",
    "Error !! notes.txt 5",
    "DAQiFi/a.bin 3",
])
def test_a_listed_file_is_a_file_row(line) -> None:
    assert _is_file_row(line)


def test_an_scpi_error_ending_in_a_number_still_fails_the_listing() -> None:
    _, list_files = _list(b"DAQiFi/a.bin 3\r\n**ERROR: -200, 5\r\n__END_OF_LIST__ OK\r\n")
    with pytest.raises(SdCardOperationException):
        list_files()


@pytest.mark.parametrize("lines", [
    ["Error !! No SD Card Detected", '**ERROR: -200, "Execution error"'],
    ["[Error:4]Failed to open directory [DAQiFi]", "__END_OF_LIST__ FAILED"],
], ids=["no card", "directory"])
def test_the_shared_checks_still_raise_for_bare_lines(lines) -> None:
    """DaqifiStreamingDevice's listing runs these two checks."""
    with pytest.raises(SdCardOperationException):
        throw_if_sd_card_reported_error(lines)
    with pytest.raises(SdCardOperationException):
        check_sd_card_listing(lines)
