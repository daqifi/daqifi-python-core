"""A download that did not finish must not hand its rest to the next one (#268).

The board answers each ``SD:GET`` in order on one stream. When a download
gives up before the file's end-of-file marker, the rest of that file is still
coming, and on the same object the next download used to read it as its own
file, with no error.
"""
import time

import pytest
import serial

from daqifi.device import NyquistDevice
from daqifi.exceptions import SdCardBusyException

MARKER = b"__END_OF_FILE__\r\n"
OLD = b"OLD-" * 2000


class _InOrderBoard:
    """Answers each GET after the previous answer has been sent in full. The
    files named in ``slow`` send half at once and the rest ``delay_s`` later."""

    def __init__(self, files, slow=(), delay_s=0.6):
        self.files, self.slow, self.delay_s = files, set(slow), delay_s
        self.timeline = []  # (due, bytes)
        self.written = []
        self.out_waiting = 0
        self.is_open = True
        self.timeout = 0.1

    def write(self, data):
        self.written.append(bytes(data))
        name = bytes(data).decode().split('"')[1]
        body = self.files[name] + MARKER
        start = max([due for due, _ in self.timeline] + [time.monotonic()])
        if name in self.slow:
            half = len(body) // 2
            self.timeline += [(start, body[:half]), (start + self.delay_s, body[half:])]
        else:
            self.timeline.append((start, body))
        return len(data)

    def _due(self):
        now = time.monotonic()
        return [c for c in self.timeline if c[0] <= now]

    @property
    def in_waiting(self):
        return sum(len(b) for _, b in self._due())

    def read(self, n=1):
        out = bytearray()
        for chunk in self._due():
            self.timeline.remove(chunk)
            out += chunk[1]
        return bytes(out)

    def flush(self):
        pass

    def reset_input_buffer(self):
        pass


def _device(board):
    device = NyquistDevice("COM41")
    device._comm._serial = board
    device._comm.is_open = lambda: True
    return device


def _get(device, getter, name, timeout):
    data = getattr(device, getter)(name, timeout=timeout)
    return data.encode("ascii") if isinstance(data, str) else data


GETTERS = ["sd_get_file", "sd_get_file_binary"]


@pytest.mark.parametrize("getter", GETTERS)
def test_a_download_after_a_timed_out_one_is_refused_and_sends_nothing(getter) -> None:
    board = _InOrderBoard({"old.bin": OLD, "new.bin": b"GOOD"}, slow={"old.bin"})
    device = _device(board)
    with pytest.raises(TimeoutError):
        _get(device, getter, "old.bin", timeout=0.2)
    sent = len(board.written)
    with pytest.raises(SdCardBusyException, match="Reconnect"):
        _get(device, getter, "new.bin", timeout=2.0)
    assert len(board.written) == sent


@pytest.mark.parametrize("getter", GETTERS)
def test_downloads_that_finish_do_not_block_the_next(getter) -> None:
    board = _InOrderBoard({"a.bin": b"AAAA", "b.bin": b"BBBB"})
    device = _device(board)
    assert _get(device, getter, "a.bin", timeout=2.0) == b"AAAA"
    assert _get(device, getter, "b.bin", timeout=2.0) == b"BBBB"


def test_a_get_whose_send_did_not_complete_also_refuses_the_next() -> None:
    # The command may have gone out even though the drain gave up.
    board = _InOrderBoard({"a.bin": b"AAAA"})
    board.out_waiting = 1
    device = _device(board)
    device._comm.send_drain_timeout = 0.05
    with pytest.raises(serial.SerialTimeoutException):
        device.sd_get_file("a.bin", timeout=1.0)
    board.out_waiting = 0
    with pytest.raises(SdCardBusyException):
        device.sd_get_file("a.bin", timeout=1.0)


SD_CALLS = [
    ("sd_enable", ()),
    ("sd_list_files", ()),
    ("sd_delete_file", ("old.bin",)),
    ("sd_format", ()),
    ("sd_set_logging", ("log.bin",)),
    ("sd_benchmark", ()),
]


@pytest.mark.parametrize("call, args", SD_CALLS, ids=[c for c, _ in SD_CALLS])
def test_the_other_sd_calls_are_refused_too_and_send_nothing(call, args) -> None:
    # Measured on main: after a timed-out download, sd_list_files() returned
    # the old file's rows as the listing.
    board = _InOrderBoard({"old.bin": OLD}, slow={"old.bin"})
    device = _device(board)
    with pytest.raises(TimeoutError):
        device.sd_get_file_binary("old.bin", timeout=0.2)
    sent = len(board.written)
    with pytest.raises(SdCardBusyException, match=r"Reconnect the device \(connect\(\) again\)"):
        getattr(device, call)(*args)
    assert len(board.written) == sent
