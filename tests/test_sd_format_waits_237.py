"""#237: format_sd_card returns once the device has finished formatting and
SD storage is off.

The firmware answers SD:FORmat at once, erases in the background, and refuses
SD:ENAble 0 with -200 until it is done. format_sd_card used to send SD:ENAble 0
straight away and ignore the refusal, so SD stayed on, and the next SD command
could be refused too. Firmware with daqifi/daqifi-nyquist-firmware#1529 then
also refuses a stream over WiFi.
"""

import importlib.util
import os
import threading
import time

import pytest

from daqifi import devices
from daqifi.exceptions import SdCardNotPresentException, SdCardOperationException

_HERE = os.path.dirname(__file__)
_spec = importlib.util.spec_from_file_location(
    "sd_fakes_237",
    os.path.join(_HERE, "portomatic-generated", "test_sd_card_operations_impl.py"),
)
_fakes = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_fakes)

REFUSED = b'-200,"Execution error"\r\n'
# What the firmware writes before its -200 without a card
# (SCPI_CheckSDCardPresent, SCPIStorageSD.c).
NO_CARD = b"Error !! No SD Card Detected\r\n"


class _Firmware:
    """The part of the firmware a format touches, behind the stream's write().

    ``polls`` is how many SD:FORmat? queries report 1 before ``result``.
    ``lag`` is how many SD:ENAble 0 are still refused after that.
    ``stale`` is an earlier format's result that nobody has read.
    ``old`` is firmware before v3.5.0: no SD:FORmat?, and SD:FORmat answers
    only once the card is formatted.
    """

    def __init__(self, stream, polls=2, result=2, lag=0, format_error=None,
                 silent=False, chatter=False, stale=0, old=False,
                 mute=False, card=True, no_state=False):
        self.stream = stream
        self.polls, self.result, self.lag = polls, result, lag
        self.format_error = format_error
        self.silent, self.chatter = silent, chatter
        self.status, self.old, self.mute = stale, old, mute
        self.card, self.no_state = card, no_state
        self.formatting = False
        self.sd_on = False
        self.errors = []
        self.log = []
        stream.response_map = {}
        self._write = stream.write
        stream.write = self.write

    def write(self, data):
        n = self._write(data)
        for line in bytes(data).splitlines():
            command = line.strip()
            if command:
                self.log.append(command.decode())
                self._run(command)
        return n

    def _run(self, command):
        if command == b"*CLS":
            self.errors.clear()
        elif command == b"SYSTem:ERRor?":
            self.stream.feed(self.errors.pop(0) if self.errors else b'0,"No error"\r\n')
        elif command == b"SYSTem:STORage:SD:ENAble 1":
            self.sd_on = True
        elif command == b"SYSTem:STORage:SD:ENAble 0":
            if self.formatting or self.lag > 0:
                if not self.formatting:
                    self.lag -= 1
                self.errors.append(REFUSED)
            else:
                self.sd_on = False
        elif command == b"SYSTem:STORage:SD:ENAble?" and not self.old:
            if not self.no_state:
                self.stream.feed(b"%d\r\n" % self.sd_on)
        elif command == b"SYSTem:STORage:SD:FORmat":
            if not self.card:
                self.stream.feed(NO_CARD + b'**ERROR: -200, "Execution error"\r\n')
                self.errors.append(REFUSED)
            elif self.format_error:
                self.errors.append(self.format_error)
            elif not self.old:
                self.formatting = True
        elif command == b"SYSTem:STORage:SD:FORmat?":
            if self.mute:
                return
            if self.old:
                self.errors.append(b'-113,"Undefined header"\r\n')
                self.stream.feed(b'**ERROR: -113, "Undefined header"\r\n')
                return
            if not self.formatting:
                self.stream.feed(b"%d,0\r\n" % self.status)
                self.status = 0
                return
            if self.chatter:
                self.stream.feed(b"still here\r\n")
            if self.silent:
                return
            if self.polls > 0:
                self.polls -= 1
                self.stream.feed(b"1,40\r\n")
            else:
                self.formatting = False
                self.stream.feed(b"%d,100\r\n" % self.result)


@pytest.fixture
def board(monkeypatch):
    monkeypatch.setattr(devices, "_SD_FORMAT_POLL_INTERVAL_S", 0.01)
    device = _fakes._make_device_with_serial_facade()

    def make(**kwargs):
        return device, _Firmware(device._transport.stream, **kwargs)

    yield make
    device.disconnect()


def test_sd_is_off_when_format_returns(board):
    device, fw = board(polls=3)
    device.format_sd_card()
    assert not fw.formatting
    assert fw.sd_on is False
    assert fw.log.count("SYSTem:STORage:SD:FORmat?") == 1 + 4     # one before it
    assert fw.errors == []
    # Nothing tried to turn SD off while the format ran.
    off = fw.log.index("SYSTem:STORage:SD:ENAble 0")
    assert off > max(i for i, c in enumerate(fw.log) if c.endswith("FORmat?"))


def test_lan_comes_back_after_the_format(board):
    device, fw = board()
    device.format_sd_card()
    assert fw.log[-1] == "SYSTem:COMMunicate:LAN:ENAbled 1"


def test_an_older_error_is_not_taken_for_a_refusal(board):
    device, fw = board()
    fw.errors.append(b'-113,"Undefined header"\r\n')
    device.format_sd_card()
    assert fw.sd_on is False


def test_the_disable_is_tried_again_while_the_device_counts_as_busy(board):
    device, fw = board(lag=2)
    device.format_sd_card()
    assert fw.sd_on is False


def test_a_disable_that_keeps_being_refused_raises(board, monkeypatch):
    monkeypatch.setattr(devices, "_SD_FORMAT_TIMEOUT_S", 0.5)
    device, fw = board(lag=10**9)
    with pytest.raises(SdCardOperationException, match="that SD storage is off"):
        device.format_sd_card()
    assert fw.sd_on is True


def test_a_late_no_error_does_not_prove_that_sd_is_off(board, monkeypatch):
    """Every disable is refused, and the error queue's end arrives late."""
    monkeypatch.setattr(devices, "_SD_FORMAT_TIMEOUT_S", 3.0)
    device, fw = board(lag=10**9)
    feed = fw.stream.feed
    armed = []

    def late_end(data):
        if armed and data.startswith(b"0,"):
            threading.Timer(0.8, feed, [data]).start()
        else:
            armed.extend([1] * data.startswith(b"2,"))
            feed(data)

    fw.stream.feed = late_end
    with pytest.raises(SdCardOperationException, match="that SD storage is off"):
        device.format_sd_card()
    assert fw.sd_on is True


def test_an_unanswered_sd_state_ends_the_wait(board, monkeypatch):
    monkeypatch.setattr(devices, "_SD_FORMAT_SILENCE_S", 0.5)
    monkeypatch.setattr(devices, "_SD_FORMAT_REPLY_TIMEOUT_S", 0.3)
    device, fw = board(no_state=True)
    start = time.monotonic()
    with pytest.raises(SdCardOperationException, match="that SD storage is off"):
        device.format_sd_card()
    assert time.monotonic() - start < 5.0


def test_a_refused_disable_on_older_firmware_raises(board):
    device, fw = board(old=True, lag=10**9)
    with pytest.raises(SdCardOperationException, match="that SD storage is off"):
        device.format_sd_card()


def test_a_failed_format_raises(board):
    device, fw = board(result=-1)
    with pytest.raises(SdCardOperationException, match="format failed"):
        device.format_sd_card()
    assert fw.sd_on is False
    assert fw.log[-1] == "SYSTem:COMMunicate:LAN:ENAbled 1"


def test_a_lost_result_is_not_a_success(board):
    device, fw = board(result=0)
    with pytest.raises(SdCardOperationException, match="result was lost"):
        device.format_sd_card()
    assert fw.sd_on is False


def test_a_failure_whose_reply_comes_too_late_is_not_a_success(board, monkeypatch):
    """The device reports a result once. This one arrives after the wait for
    it, during the pause before the next question."""
    monkeypatch.setattr(devices, "_SD_FORMAT_REPLY_TIMEOUT_S", 0.2)
    monkeypatch.setattr(devices, "_SD_FORMAT_POLL_INTERVAL_S", 0.6)
    device, fw = board(polls=0, result=-1)
    feed, late = fw.stream.feed, []

    def slow_result(data):
        if data.startswith(b"-1,"):
            late.append(threading.Timer(0.5, feed, [data]))
            late[0].start()
        else:
            feed(data)

    fw.stream.feed = slow_result
    with pytest.raises(SdCardOperationException, match="result was lost"):
        device.format_sd_card()
    assert late


def test_a_slow_reply_is_still_read(board):
    """2.3 s is later than a healthy device answers, and not lost."""
    device, fw = board(polls=0, result=-1)
    feed = fw.stream.feed
    fw.stream.feed = lambda data: (
        threading.Timer(2.3, feed, [data]).start()
        if data.startswith(b"-1,") else feed(data)
    )
    with pytest.raises(SdCardOperationException, match="format failed"):
        device.format_sd_card()


def test_a_refused_format_raises_without_polling(board):
    device, fw = board(format_error=REFUSED)
    with pytest.raises(SdCardOperationException, match="refused to format"):
        device.format_sd_card()
    assert fw.log.count("SYSTem:STORage:SD:FORmat?") == 1    # the one before
    assert fw.sd_on is False


def test_no_card_is_named(board):
    device, fw = board(card=False)
    with pytest.raises(SdCardNotPresentException):
        device.format_sd_card()
    assert fw.log.count("SYSTem:STORage:SD:FORmat?") == 1    # the one before


@pytest.mark.parametrize("stale", [2, -1])
def test_an_earlier_formats_result_is_not_taken_for_this_ones(board, stale):
    device, fw = board(stale=stale, polls=3)
    device.format_sd_card()
    assert not fw.formatting
    assert fw.sd_on is False


def test_firmware_without_the_status_query_is_not_polled(board):
    device, fw = board(old=True)
    device.format_sd_card()
    assert "SYSTem:STORage:SD:FORmat" in fw.log
    assert fw.log.count("SYSTem:STORage:SD:FORmat?") == 1
    assert fw.sd_on is False


def test_firmware_without_the_status_query_still_reports_a_failure(board):
    device, fw = board(old=True, format_error=REFUSED)
    with pytest.raises(SdCardOperationException, match="or failed to"):
        device.format_sd_card()


def test_a_device_that_does_not_answer_is_not_formatted(board, monkeypatch):
    monkeypatch.setattr(devices, "_SD_STOP_ERROR_REPLY_TIMEOUT_MS", 500)
    device, fw = board(mute=True)
    with pytest.raises(SdCardOperationException, match="was not formatted"):
        device.format_sd_card()
    assert "SYSTem:STORage:SD:FORmat" not in fw.log


@pytest.mark.parametrize("kwargs, text", [
    (dict(polls=10**9), "still formatting"),
    (dict(silent=True), "outcome is unknown"),
    (dict(silent=True, chatter=True), "outcome is unknown"),
])
def test_the_wait_is_bounded(board, monkeypatch, kwargs, text):
    monkeypatch.setattr(devices, "_SD_FORMAT_TIMEOUT_S", 1.0)
    monkeypatch.setattr(devices, "_SD_FORMAT_SILENCE_S", 1.0)
    monkeypatch.setattr(devices, "_SD_FORMAT_REPLY_TIMEOUT_S", 0.3)
    device, fw = board(**kwargs)
    start = time.monotonic()
    with pytest.raises(SdCardOperationException, match=text):
        device.format_sd_card()
    # The limit, plus the last poll's own teardown.
    assert time.monotonic() - start < 5.0
    assert fw.log[-1] == "SYSTem:COMMunicate:LAN:ENAbled 1"


def test_a_pause_in_the_answers_is_not_the_end(board, monkeypatch):
    monkeypatch.setattr(devices, "_SD_FORMAT_REPLY_TIMEOUT_S", 0.2)
    device, fw = board(polls=6)
    unanswered = {3, 4}
    run = fw._run

    def skipping(command):
        if command == b"SYSTem:STORage:SD:FORmat?":
            if fw.log.count(command.decode()) in unanswered:
                return
        run(command)

    fw._run = skipping
    device.format_sd_card()
    assert fw.log.count("SYSTem:STORage:SD:FORmat?") == 1 + 7 + 2
    assert fw.sd_on is False


def test_no_stream_is_started(board):
    device, fw = board()
    device.start_streaming()
    fw.log.clear()
    device.format_sd_card()
    assert fw.log[0] == "SYSTem:STReam:STOP"
    assert not any(c.startswith("SYSTem:STReam:START") for c in fw.log)
    assert not device.is_streaming
