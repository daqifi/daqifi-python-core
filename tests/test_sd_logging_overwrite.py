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
    query at all after the named command.
    """

    def __init__(self, refuse=None, stale=(), err_delay_after=None,
                 err_delay_s=0.0, mute_after=None) -> None:
        super().__init__({})
        self.response_map = {}
        self.refuse = dict(refuse or {})
        self.queue: List[bytes] = list(stale)
        self.err_delay_after = err_delay_after
        self.err_delay_s = err_delay_s
        self.mute_after = mute_after
        self._delay_armed = False
        self._muted = False

    def write(self, data: bytes) -> int:
        b = bytes(data)
        self.written.append(b)
        if b"SYSTem:ERRor?" in b:
            if self._muted:
                return len(b)
            reply = self.queue.pop(0) if self.queue else NO_ERROR
            if self._delay_armed:
                self._delay_armed = False
                threading.Timer(self.err_delay_s, self.feed, args=(reply,)).start()
            else:
                self.feed(reply)
            return len(b)
        for trigger, error in self.refuse.items():
            if trigger in b:
                self.queue.append(error)
        if self.err_delay_after is not None and self.err_delay_after in b:
            self._delay_armed = True
        if self.mute_after is not None and self.mute_after in b:
            self._muted = True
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
        # And one before the sequence, emptying the queue.
        assert "SYSTem:ERRor?" in lines[0]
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


def test_an_old_error_is_drained_not_blamed_on_the_start() -> None:
    sd = _device(stale=[b'-113,"Undefined header"\r\n'])
    try:
        assert sd.start_sd_card_logging(file_name="run.bin") == "run.bin"
        assert sd.is_logging_to_sd_card is True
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
