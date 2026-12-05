"""SD log start: the overwrite opt-in, and refusals read from the error queue.

Firmware with daqifi/daqifi-nyquist-firmware#1124 refuses by default to start
a log whose file is already on the card. ``SYSTem:STORage:SD:FILE "<name>",1``
grants the overwrite for that name (``SCPI_StorageSDLoggingSet``: an optional
Int32 after the name, 0 when omitted). daqifi/daqifi-core#1086 is the .NET
counterpart.

What this file pins:

- ``overwrite=False`` sends exactly the command it sent before; only
  ``overwrite=True`` adds ``,1``, and only a real bool is accepted;
- ``start_sd_card_logging`` reads ``SYSTem:ERRor?`` after ``SD:FILE`` and
  after ``START``: a queued error raises ``SdCardLoggingRefusedException``
  naming the step, a refused ``SD:FILE`` never reaches ``START``, and the
  session is not marked as logging;
- no answer at all is "unconfirmed", not success and not a refusal;
- the wait after ``START`` outlasts #1124's manifest scan (~5 s cap, can
  overrun), so a slow but successful start is not read as unconfirmed.
"""

import importlib.util
import os
import threading
from typing import List

import pytest

import daqifi.devices as devices_mod
from daqifi._internal import scpi_commands
from daqifi.device import NyquistDevice
from daqifi.exceptions import SdCardLoggingRefusedException, SdCardOperationException

_HERE = os.path.dirname(__file__)
_spec = importlib.util.spec_from_file_location(
    "sd_fakes", os.path.join(_HERE, "portomatic-generated", "test_sd_card_operations_impl.py")
)
_fakes = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_fakes)

NO_ERROR = b'0,"No error"\r\n'


class _ErrorQueueStream(_fakes._ScriptedSerialStream):
    """A serial fake with a real SCPI error queue.

    ``refuse`` maps a command substring to the error the device queues when
    it receives that command. ``SYSTem:ERRor?`` pops the oldest entry, or
    answers ``0,"No error"``. ``err_delay_after`` delays the FIRST error-query
    reply after the named command, the way #1124's START holds the SCPI task
    while it scans manifests; ``mute_after`` makes the device answer no error
    query at all after the named command. ``noise_after_start`` is fed 50 ms
    after the first error query that follows START, ahead of a delayed reply:
    an echo or prompt line that must not end the wait.
    """

    def __init__(self, refuse=None, stale=(), err_delay_after=None,
                 err_delay_s=0.0, mute_after=None, noise_after_start=None,
                 prefix_after=None, prefix=b"", feed_after=None, feed=b"") -> None:
        super().__init__({})
        self.response_map = {}
        self.refuse = dict(refuse or {})
        self.queue: List[bytes] = list(stale)
        self.err_delay_after = err_delay_after
        self.err_delay_s = err_delay_s
        self.mute_after = mute_after
        self._delay_armed = False
        self._muted = False
        self.noise_after_start = noise_after_start
        self._noise_armed = False
        # ``prefix`` is glued in front of the first error reply after the
        # command ``prefix_after``: a protobuf frame still arriving.
        self.prefix_after = prefix_after
        self.prefix = prefix
        self._prefix_armed = False
        # ``feed`` arrives on the wire right after the command ``feed_after``:
        # the last protobuf frame of a stream that command stopped.
        self.feed_after = feed_after
        self.feed_bytes = feed

    def write(self, data: bytes) -> int:
        b = bytes(data)
        self.written.append(b)
        if b"SYSTem:ERRor?" in b:
            if self._muted:
                return len(b)
            reply = self.queue.pop(0) if self.queue else NO_ERROR
            if self._prefix_armed:
                self._prefix_armed = False
                reply = self.prefix + reply
            if self._noise_armed:
                self._noise_armed = False
                threading.Timer(0.05, self.feed, args=(self.noise_after_start,)).start()
            if self._delay_armed:
                self._delay_armed = False
                threading.Timer(self.err_delay_s, self.feed, args=(reply,)).start()
            else:
                self.feed(reply)
            return len(b)
        if b"*CLS" in b:
            self.queue.clear()
        if self.feed_after is not None and self.feed_after in b:
            self.feed(self.feed_bytes)
        for trigger, error in self.refuse.items():
            if trigger in b:
                self.queue.append(error)
        if self.err_delay_after is not None and self.err_delay_after in b:
            self._delay_armed = True
        if self.mute_after is not None and self.mute_after in b:
            self._muted = True
        if self.noise_after_start is not None and b"STReam:START" in b:
            self._noise_armed = True
        if self.prefix_after is not None and self.prefix_after in b:
            self._prefix_armed = True
        return len(b)


def _device(**stream_kwargs):
    # The stream is in place before connect(), so nothing reads the default
    # fake; what connect() itself wrote is cleared, so the order assertions
    # below see only the start sequence.
    transport = _fakes._ScriptedTransport()
    transport.stream = _ErrorQueueStream(**stream_kwargs)
    sd = _fakes._UsbLikeStreamingDevice(name="sd-test", transport=transport)
    sd.connect()
    transport.stream.written.clear()
    return sd


def _written(sd) -> List[str]:
    return [w.decode(errors="replace").strip() for w in sd._transport.stream.written]


def _index(lines: List[str], needle: str) -> int:
    return next(i for i, line in enumerate(lines) if needle in line)


# ---- the command ------------------------------------------------------------


def test_default_command_is_unchanged() -> None:
    assert (scpi_commands.set_sd_logging_file_name("run.bin").data
            == 'SYSTem:STORage:SD:FILE "run.bin"')
    assert (scpi_commands.set_sd_logging_file_name("run.bin", overwrite=False).data
            == 'SYSTem:STORage:SD:FILE "run.bin"')


def test_overwrite_appends_the_grant() -> None:
    assert (scpi_commands.set_sd_logging_file_name("run.bin", overwrite=True).data
            == 'SYSTem:STORage:SD:FILE "run.bin",1')


@pytest.mark.parametrize("value", [1, 0, "yes", "no", None])
def test_overwrite_must_be_a_bool(value) -> None:
    with pytest.raises(TypeError, match="bool"):
        scpi_commands.set_sd_logging_file_name("run.bin", overwrite=value)


def test_legacy_sd_set_logging_passes_the_grant(monkeypatch) -> None:
    device = NyquistDevice("COM41")
    sent: List[str] = []

    def fake_send(data):
        sent.append(data)
        return True, None

    monkeypatch.setattr(device._comm, "send_command_with_error", fake_send)
    device.sd_set_logging("run.bin")
    device.sd_set_logging("run.bin", overwrite=True)
    assert sent == ['SYSTem:STORage:SD:FILE "run.bin"',
                    'SYSTem:STORage:SD:FILE "run.bin",1']


# ---- start_sd_card_logging ----------------------------------------------------


def test_default_start_sends_no_grant_and_checks_both_steps() -> None:
    sd = _device()
    try:
        assert sd.start_sd_card_logging(file_name="run.bin") == "run.bin"
        lines = _written(sd)
        assert 'SYSTem:STORage:SD:FILE "run.bin"' in lines
        assert not any(",1" in line and "SD:FILE" in line for line in lines)
        # An error query directly after SD:FILE and directly after START.
        f, s = _index(lines, "SD:FILE"), _index(lines, "STReam:START")
        assert "SYSTem:ERRor?" in lines[f + 1]
        assert "SYSTem:ERRor?" in lines[s + 1]
        # And *CLS before the sequence, clearing the queue.
        assert lines[0] == "*CLS"
        assert sd.is_logging_to_sd_card is True
    finally:
        sd.disconnect()


def test_overwrite_start_sends_the_grant() -> None:
    sd = _device()
    try:
        sd.start_sd_card_logging(file_name="run.bin", overwrite=True)
        assert 'SYSTem:STORage:SD:FILE "run.bin",1' in _written(sd)
        assert sd.is_logging_to_sd_card is True
    finally:
        sd.disconnect()


def test_a_bad_overwrite_value_sends_nothing() -> None:
    sd = _device()
    try:
        with pytest.raises(TypeError):
            sd.start_sd_card_logging(file_name="run.bin", overwrite="yes")
        assert _written(sd) == []
    finally:
        sd.disconnect()


def test_a_refused_start_raises_and_is_not_logging() -> None:
    """The #1124 case: the file exists, no grant, START queues -200."""
    sd = _device(refuse={b"STReam:START": b'-200,"Execution error"\r\n'})
    try:
        with pytest.raises(SdCardLoggingRefusedException) as ei:
            sd.start_sd_card_logging(file_name="run.bin")
        assert ei.value.step == "START"
        assert ei.value.last_scpi_error == '-200,"Execution error"'
        assert sd.is_logging_to_sd_card is False
        assert sd.is_streaming is False
        lines = _written(sd)
        # The existing rollback ran: LAN is back on.
        assert any("LAN:ENAbled 1" in line for line in lines)
    finally:
        sd.disconnect()


def test_a_refused_file_name_never_reaches_start() -> None:
    """After a refused SD:FILE the staged name may be the wrong one or lack
    the grant, so START must not follow. The -108 is what pre-#1124
    firmware answers to the grant (hardware, 3.9.1)."""
    sd = _device(refuse={b"SD:FILE": b'-108,"Parameter not allowed"\r\n'})
    try:
        with pytest.raises(SdCardLoggingRefusedException) as ei:
            sd.start_sd_card_logging(file_name="run.bin", overwrite=True)
        assert ei.value.step == "SD:FILE"
        lines = _written(sd)
        assert not any("STReam:START" in line for line in lines)
        assert sd.is_logging_to_sd_card is False
        assert any("LAN:ENAbled 1" in line for line in lines)
    finally:
        sd.disconnect()


def test_an_old_error_is_cleared_not_blamed_on_the_start() -> None:
    sd = _device(stale=[b'-113,"Undefined header"\r\n'])
    try:
        assert sd.start_sd_card_logging(file_name="run.bin") == "run.bin"
        assert sd.is_logging_to_sd_card is True
        lines = _written(sd)
        assert _index(lines, "*CLS") < _index(lines, "SD:FILE")
        assert _index(lines, "SD:FILE") < _index(lines, "SYSTem:ERRor?")
    finally:
        sd.disconnect()


def test_no_answer_after_start_is_unconfirmed_not_refused(monkeypatch) -> None:
    monkeypatch.setattr(devices_mod, "_SD_START_ERROR_REPLY_TIMEOUT_MS", 300)
    sd = _device(mute_after=b"STReam:START")
    try:
        with pytest.raises(SdCardOperationException, match="could not be confirmed") as ei:
            sd.start_sd_card_logging(file_name="run.bin")
        assert not isinstance(ei.value, SdCardLoggingRefusedException)
        assert sd.is_logging_to_sd_card is False
    finally:
        sd.disconnect()


# ---- the wait after START ------------------------------------------------------


def test_the_wait_after_start_outlasts_the_manifest_scan() -> None:
    # #1124's scan is capped at about 5 s and can overrun.
    assert devices_mod._SD_START_ERROR_REPLY_TIMEOUT_MS >= 10_000


@pytest.mark.parametrize("budget_ms, should_start", [(2000, True), (300, False)])
def test_a_slow_start_reply(monkeypatch, budget_ms, should_start) -> None:
    """The wait after START is what decides a slow reply. With room for the
    delay the start is confirmed; the same fake with too little room reads
    as unconfirmed, which proves the delay is really exercised. Scaled down
    from the real 10 s so the test stays fast."""
    monkeypatch.setattr(devices_mod, "_SD_START_ERROR_REPLY_TIMEOUT_MS", budget_ms)
    sd = _device(err_delay_after=b"STReam:START", err_delay_s=1.0)
    try:
        if should_start:
            assert sd.start_sd_card_logging(file_name="run.bin") == "run.bin"
            assert sd.is_logging_to_sd_card is True
        else:
            with pytest.raises(SdCardOperationException, match="could not be confirmed"):
                sd.start_sd_card_logging(file_name="run.bin")
            assert sd.is_logging_to_sd_card is False
    finally:
        sd.disconnect()


# ---- audit r1 -----------------------------------------------------------------


def test_a_line_before_a_slow_reply_does_not_end_the_wait(monkeypatch) -> None:
    """r1 HIGH: an echo 50 ms after the query, then the reply 1 s later. An
    inactivity rule (200 ms) would stop at the echo and roll back a start
    that succeeded; the wait is for the reply's shape."""
    monkeypatch.setattr(devices_mod, "_SD_START_ERROR_REPLY_TIMEOUT_MS", 3000)
    sd = _device(err_delay_after=b"STReam:START", err_delay_s=1.0,
                 noise_after_start=b"SYSTem:STReam:START 1000\r\n")
    try:
        assert sd.start_sd_card_logging(file_name="run.bin") == "run.bin"
        assert sd.is_logging_to_sd_card is True
    finally:
        sd.disconnect()


def test_a_running_stream_is_stopped_before_the_queue_is_read() -> None:
    """r1 MEDIUM: binary samples on the port would corrupt the text reads."""
    sd = _device()
    try:
        sd.start_streaming()
        sd._transport.stream.written.clear()
        sd.start_sd_card_logging(file_name="run.bin")
        lines = _written(sd)
        assert _index(lines, "STReam:STOP") < _index(lines, "SYSTem:ERRor?")
    finally:
        sd.disconnect()


def test_an_idle_start_sends_no_stop() -> None:
    sd = _device()
    try:
        sd.start_sd_card_logging(file_name="run.bin")
        assert not any("STReam:STOP" in line for line in _written(sd))
    finally:
        sd.disconnect()


def test_a_refused_configuration_step_is_not_blamed_on_start() -> None:
    """r1 blind HIGH: a refused FORmat with a START that would succeed. The
    check before START catches it, and START is never sent."""
    sd = _device(refuse={b"STReam:FORmat": b'-224,"Illegal parameter value"\r\n'})
    try:
        with pytest.raises(SdCardLoggingRefusedException) as ei:
            sd.start_sd_card_logging(file_name="run.bin")
        assert ei.value.step == "configuration"
        assert not any("STReam:START" in line for line in _written(sd))
        assert sd.is_logging_to_sd_card is False
    finally:
        sd.disconnect()


def test_an_unconfirmed_start_is_stopped_before_the_rollback(monkeypatch) -> None:
    """r1 blind HIGH: START may be running, and the device refuses the
    rollback mid-stream, so STOP goes first."""
    monkeypatch.setattr(devices_mod, "_SD_START_ERROR_REPLY_TIMEOUT_MS", 300)
    sd = _device(mute_after=b"STReam:START")
    try:
        with pytest.raises(SdCardOperationException, match="could not be confirmed"):
            sd.start_sd_card_logging(file_name="run.bin")
        lines = _written(sd)
        s, stop = _index(lines, "STReam:START"), _index(lines, "STReam:STOP")
        assert s < stop < _index(lines, "LAN:ENAbled 1")
        assert sd.is_streaming is False
    finally:
        sd.disconnect()


def test_a_refused_start_sends_no_stop() -> None:
    """A START the device refused started nothing; a STOP could end another
    client's session."""
    sd = _device(refuse={b"STReam:START": b'-200,"Execution error"\r\n'})
    try:
        with pytest.raises(SdCardLoggingRefusedException):
            sd.start_sd_card_logging(file_name="run.bin")
        lines = _written(sd)
        assert not any("STReam:STOP" in line for line in lines[_index(lines, "STReam:START"):])
    finally:
        sd.disconnect()


@pytest.mark.parametrize("outcome", ["unconfirmed", "refused"])
def test_cached_sizes_are_forgotten_once_start_is_sent(monkeypatch, outcome) -> None:
    """r1 MEDIUM (both legs): START may rewrite the file even when its check
    fails, so a listed size must not survive to bound a later download."""
    from daqifi.sdcard import SdCardFileInfo

    monkeypatch.setattr(devices_mod, "_SD_START_ERROR_REPLY_TIMEOUT_MS", 300)
    kwargs = ({"mute_after": b"STReam:START"} if outcome == "unconfirmed"
              else {"refuse": {b"STReam:START": b'-200,"Execution error"\r\n'}})
    sd = _device(**kwargs)
    try:
        sd._sd_card_files = [SdCardFileInfo(file_name="run.bin", size=3)]
        with pytest.raises(SdCardOperationException):
            sd.start_sd_card_logging(file_name="run.bin", overwrite=True)
        assert [f.size for f in sd.sd_card_files] == [None]
    finally:
        sd.disconnect()


def test_a_refused_file_name_tells_the_caller_the_name_may_be_staged() -> None:
    sd = _device(refuse={b"SD:FILE": b'-108,"Parameter not allowed"\r\n'})
    try:
        with pytest.raises(SdCardLoggingRefusedException, match="set the name again"):
            sd.start_sd_card_logging(file_name="run.bin", overwrite=True)
    finally:
        sd.disconnect()


# ---- audit r2 -----------------------------------------------------------------


@pytest.mark.parametrize("fmt, code", [("CSV", 2), ("JSON", 1)])
def test_a_refused_start_puts_the_live_stream_settings_back(fmt, code) -> None:
    """r2 HIGH (both legs): a refused START left FORmat on CSV/JSON and the
    interface on SD, so a later start_streaming() reported success while the
    protobuf parser got text, or nothing. The rollback now restores both, as
    stop_sd_card_logging does."""
    from daqifi.devices import SdCardLogFormat

    sd = _device(refuse={b"STReam:START": b'-200,"Execution error"\r\n'})
    try:
        with pytest.raises(SdCardLoggingRefusedException):
            sd.start_sd_card_logging(file_name="run.csv", format=getattr(SdCardLogFormat, fmt))
        lines = _written(sd)
        after = lines[_index(lines, "STReam:START"):]
        assert f"SYSTem:STReam:FORmat {code}" in lines
        assert "SYSTem:STReam:FORmat 0" in after
        assert any(line.startswith("SYSTem:STReam:INTerface 0") for line in after)
    finally:
        sd.disconnect()


@pytest.mark.parametrize("fmt", ["CSV", "JSON"])
def test_a_failed_second_start_restores_the_stopped_recordings_format(fmt) -> None:
    """r3 HIGH (both legs): the second start stops a CSV/JSON recording and
    fails at SD:FILE, before its own FORmat. The format to undo was set by
    the recording it stopped, so the restore is unconditional."""
    from daqifi.devices import SdCardLogFormat

    sd = _device()
    try:
        sd.start_sd_card_logging(file_name="first.csv", format=getattr(SdCardLogFormat, fmt))
        sd._transport.stream.refuse[b"SD:FILE"] = b'-108,"Parameter not allowed"\r\n'
        sd._transport.stream.written.clear()
        with pytest.raises(SdCardLoggingRefusedException) as ei:
            sd.start_sd_card_logging(file_name="second.bin", overwrite=True)
        assert ei.value.step == "SD:FILE"
        lines = _written(sd)
        after = lines[_index(lines, "SD:FILE"):]
        assert "SYSTem:STReam:FORmat 0" in after
        assert any(line.startswith("SYSTem:STReam:INTerface 0") for line in after)
    finally:
        sd.disconnect()


def test_the_first_check_after_a_stop_outlasts_the_sd_close(monkeypatch) -> None:
    """r3 MEDIUM (both legs): STOP holds the SCPI task while it drains and
    closes the file (up to 5 s), so the first reply after it is slow.
    Scaled down: a 1 s close passes with a 2 s budget."""
    monkeypatch.setattr(devices_mod, "_SD_STOP_ERROR_REPLY_TIMEOUT_MS", 2000)
    sd = _device()
    try:
        sd.start_sd_card_logging(file_name="first.bin")
        st = sd._transport.stream
        st.err_delay_after, st.err_delay_s = b"STReam:STOP", 1.0
        assert sd.start_sd_card_logging(file_name="second.bin") == "second.bin"
        assert sd.is_logging_to_sd_card is True
    finally:
        sd.disconnect()


def test_the_first_check_after_an_explicit_stop_outlasts_the_sd_close(monkeypatch) -> None:
    """r4 MEDIUM: stop_sd_card_logging() returns without waiting for the
    firmware, so a start right after it meets a STOP that is still closing
    the file. The first check's long wait does not depend on who stopped."""
    monkeypatch.setattr(devices_mod, "_SD_STOP_ERROR_REPLY_TIMEOUT_MS", 2000)
    sd = _device()
    try:
        sd.start_sd_card_logging(file_name="first.bin")
        st = sd._transport.stream
        st.err_delay_after, st.err_delay_s = b"STReam:STOP", 1.0
        sd.stop_sd_card_logging()
        assert sd.start_sd_card_logging(file_name="second.bin") == "second.bin"
        assert sd.is_logging_to_sd_card is True
    finally:
        sd.disconnect()


def test_the_first_check_after_a_stop_covers_the_firmware_bound() -> None:
    # SCPI_PerformStreamingStop waits up to 500 x 10 ms for SD idle.
    assert devices_mod._SD_STOP_ERROR_REPLY_TIMEOUT_MS >= 10_000


def test_no_answer_after_stopping_a_recording_rolls_back(monkeypatch) -> None:
    """r2 MEDIUM (both legs): a second start stops the first recording, then
    its first check gets no answer. That failure reaches the rollback: LAN
    back on, and the session no longer reads as logging."""
    monkeypatch.setattr(devices_mod, "_SD_STOP_ERROR_REPLY_TIMEOUT_MS", 300)
    sd = _device()
    try:
        sd.start_sd_card_logging(file_name="first.bin")
        assert sd.is_logging_to_sd_card is True
        sd._transport.stream._muted = True
        sd._transport.stream.written.clear()
        with pytest.raises(SdCardOperationException):
            sd.start_sd_card_logging(file_name="second.bin")
        lines = _written(sd)
        assert _index(lines, "STReam:STOP") < _index(lines, "LAN:ENAbled 1")
        assert sd.is_logging_to_sd_card is False
        assert sd.is_streaming is False
    finally:
        sd.disconnect()


# ---- audit r5 -----------------------------------------------------------------

# A valid protobuf frame, as the r5 audit used.
_FRAME = b"\x07\x88\x01\x02\xa8\x04\xd2\t"


@pytest.mark.parametrize("frame", [
    _FRAME,
    # r7, both legs: frames with an 0x0a byte that split the reply's line.
    bytes.fromhex("07 08 d2 09 12 02 0a 40"),
    bytes.fromhex("08 08 c0 a9 07 12 02 0a 40"),
    # r8, both legs: splits it into 0,@-113,... -- read as code 0.
    bytes.fromhex("09 08 d2 09 12 04 0a 30 2c 40"),
])
def test_a_frame_after_stop_never_reaches_a_check(frame) -> None:
    """r5/r7/r8 MEDIUMs: the last frame after STOP corrupted the reads of a
    drain that ran right after it; each round's fix to the reading missed
    another frame. Nothing is read there now: *CLS clears the queue without
    a reply, and the protobuf reader takes the frame before the first
    check. Two stale errors must not be blamed on the start either."""
    sd = _device(stale=[b'-113,"Undefined header"\r\n'] * 2,
                 feed_after=b"STReam:STOP", feed=frame)
    try:
        sd.start_streaming()
        assert sd.start_sd_card_logging(file_name="run.bin") == "run.bin"
        assert sd.is_logging_to_sd_card is True
    finally:
        sd.disconnect()


def test_a_glued_reply_in_a_step_check_is_unconfirmed_not_refused(monkeypatch) -> None:
    """No stream runs after the configuration starts, so an unreadable reply
    there is unexpected; its entry may have been an error, so it is not
    taken as clean either."""
    monkeypatch.setattr(devices_mod, "_SD_STOP_ERROR_REPLY_TIMEOUT_MS", 1000)
    sd = _device(prefix_after=b"SD:FILE", prefix=_FRAME)
    try:
        with pytest.raises(SdCardOperationException, match="could not be confirmed") as ei:
            sd.start_sd_card_logging(file_name="run.bin")
        assert not isinstance(ei.value, SdCardLoggingRefusedException)
        assert not any("STReam:START" in line for line in _written(sd))
    finally:
        sd.disconnect()


def test_a_full_firmware_error_queue_is_cleared() -> None:
    """r5 MEDIUM (blind): the firmware queue holds 17 entries
    (SCPI_ERROR_QUEUE_SIZE); 16 pops gave up one short of 0,"No error"."""
    sd = _device(stale=[b'-113,"Undefined header"\r\n'] * 17)
    try:
        assert sd.start_sd_card_logging(file_name="run.bin") == "run.bin"
    finally:
        sd.disconnect()


def test_the_pop_limit_covers_the_firmware_queue() -> None:
    assert devices_mod._SD_START_MAX_ERROR_POPS >= 17 + 1


# ---- audit r6 -----------------------------------------------------------------


def test_an_error_notification_before_a_refused_start_reply_does_not_end_the_wait(
    monkeypatch,
) -> None:
    """r6 MEDIUM: the firmware prints ``**ERROR: -200, "..."`` when START
    fails, ahead of the SYSTem:ERRor? reply. That line ends in a reply's
    shape; taking it as a mangled reply ended the wait early, so a refusal
    read as "unconfirmed" and the start sent STOP."""
    monkeypatch.setattr(devices_mod, "_SD_START_ERROR_REPLY_TIMEOUT_MS", 3000)
    sd = _device(refuse={b"STReam:START": b'-200,"Execution error"\r\n'},
                 err_delay_after=b"STReam:START", err_delay_s=1.0,
                 noise_after_start=b'**ERROR: -200, "Execution error"\r\n')
    try:
        with pytest.raises(SdCardLoggingRefusedException) as ei:
            sd.start_sd_card_logging(file_name="existing.bin")
        assert ei.value.step == "START"
        lines = _written(sd)
        start = _index(lines, "STReam:START")
        assert not any("STReam:STOP" in line for line in lines[start + 1:])
        assert sd.is_logging_to_sd_card is False
    finally:
        sd.disconnect()


# ---- audit r8 -----------------------------------------------------------------


def test_a_code_zero_reply_with_other_text_is_unconfirmed() -> None:
    """r8 MEDIUM (both legs): a frame split at its 0x0a byte left
    ``0,@-113,"Undefined header"``, which parses as code 0 and read as an
    empty queue. Code 0 means empty only as ``0,"No error"``."""
    sd = _device(refuse={b"SD:FILE": b'-113,"Undefined header"\r\n'},
                 prefix_after=b"SD:FILE", prefix=bytes.fromhex("09 08 d2 09 12 04 0a 30 2c 40"))
    try:
        with pytest.raises(SdCardOperationException, match="could not be confirmed") as ei:
            sd.start_sd_card_logging(file_name="run.bin")
        assert not isinstance(ei.value, SdCardLoggingRefusedException)
        assert not any("STReam:START" in line for line in _written(sd))
    finally:
        sd.disconnect()


def test_no_answer_after_a_stop_fails_at_the_first_check(monkeypatch) -> None:
    """Silence is not asked again: the first check waits once and the start
    is unconfirmed."""
    monkeypatch.setattr(devices_mod, "_SD_STOP_ERROR_REPLY_TIMEOUT_MS", 300)
    sd = _device(mute_after=b"STReam:STOP")
    try:
        sd.start_streaming()
        sd._transport.stream.written.clear()
        with pytest.raises(SdCardOperationException, match="after SD:FILE"):
            sd.start_sd_card_logging(file_name="run.bin")
        lines = _written(sd)
        assert sum("SYSTem:ERRor?" in line for line in lines) == 1
        assert not any("STReam:START" in line for line in lines)
    finally:
        sd.disconnect()
