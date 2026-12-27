"""#321: apply_network_configuration() must send LAN:ENAbled 1 right before
LAN:APPLY.

Over USB, an SD operation sends ENAbled 0 and restores it only afterwards
(and not at all when the connection has dropped), and a recording leaves
it at 0 until stop_sd_card_logging(). On firmware that honours the enable
flag (daqifi-nyquist-firmware#945), an APPLY at ENAbled 0 switches the
radio off, so a user setting WiFi up would turn it off instead.

apply_network_configuration() is also refused while a stream runs over USB
(an SD recording included); update_network_configuration() stops a running
stream first, as before.
"""

import importlib.util
import os

import pytest

from daqifi.enums import WifiMode, WifiSecurityType
from daqifi.network import NetworkConfiguration

_HERE = os.path.dirname(__file__)
_spec = importlib.util.spec_from_file_location(
    "sd_fakes_321",
    os.path.join(_HERE, "portomatic-generated", "test_sd_card_operations_impl.py"),
)
_fakes = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_fakes)


def _lines(device):
    written = b"".join(device._transport.stream.written)
    return [line.strip()
            for line in written.replace(b"\r\n", b"\r").split(b"\r")
            if line.strip()]


def test_apply_sends_lan_enable_immediately_before_apply():
    device = _fakes._make_device_with_serial_facade()
    try:
        device._WIFI_MODULE_RESTART_DELAY_S = 0.0
        device._SD_INTERFACE_SETTLE_DELAY_S = 0.0
        device.prepare_sd_interface()          # leaves ENAbled 0 over USB
        device.apply_network_configuration()
        lines = _lines(device)
        assert b"SYSTem:COMMunicate:LAN:ENAbled 0" in lines, lines
        applies = [i for i, line in enumerate(lines)
                   if line == b"SYSTem:COMMunicate:LAN:APPLY"]
        assert len(applies) == 1, lines
        assert lines[applies[0] - 1] == b"SYSTem:COMMunicate:LAN:ENAbled 1", lines
    finally:
        try:
            device.disconnect()
        except Exception:                                         # noqa: BLE001
            pass


_REFUSED = "while streaming over USB"
_APPLY = b"SYSTem:COMMunicate:LAN:APPLY"


def _quiet(device):
    device._WIFI_MODULE_RESTART_DELAY_S = 0.0
    device._SD_INTERFACE_SETTLE_DELAY_S = 0.0
    return device


def _close(device):
    try:
        device.disconnect()
    except Exception:                                             # noqa: BLE001
        pass


def _cfg():
    return NetworkConfiguration(ssid="AP", mode=WifiMode.EXISTING_NETWORK,
                                security_type=WifiSecurityType.WPA_PSK_PHRASE,
                                password="pw")


def _written(device):
    return b"".join(device._transport.stream.written)


def _start_recording(device):
    device.start_sd_card_logging(file_name="run.bin")


def _start_stream_after_enable(device):
    device.enable_sd_card_logging()
    device.start_streaming()


def _start_stream_after_prepare_sd(device):
    # Round 3 #1: the low-level helpers record without any SD flag.
    device.prepare_sd_interface()
    device.set_sd_logging_file_name("run.bin")
    device.start_streaming()


def _start_plain_stream(device):
    device.start_streaming()


def _enable_after_stream(device):
    device.start_streaming()
    device.enable_sd_card_logging()


@pytest.mark.parametrize("start", [
    _start_recording, _start_stream_after_enable,
    _start_stream_after_prepare_sd, _start_plain_stream,
    _enable_after_stream])
def test_apply_is_refused_while_any_usb_stream_runs(start):
    """On firmware before v3.10.0 (no mid-stream gate) ENAbled 1 + APPLY
    would restart the WiFi module mid-stream; v3.10.0 refuses both. The
    refusal comes before anything is written and changes no state."""
    device = _quiet(_fakes._make_device_with_serial_facade())
    try:
        assert device.is_usb_connection
        start(device)
        logging_before = device._is_logging_to_sd
        device._transport.stream.written.clear()
        with pytest.raises(RuntimeError, match=_REFUSED):
            device.apply_network_configuration()
        assert device._transport.stream.written == []
        assert device._is_streaming
        assert device._is_logging_to_sd == logging_before
    finally:
        _close(device)


def test_the_refusal_holds_across_a_reconnect_until_a_stop():
    """Round 3 #0: the board keeps recording when the port closes, and
    is_streaming outlives a reconnect, so neither a redundant connect() nor
    a close and connect lifts the refusal; stop_streaming() does, and is
    the remedy for a stream the board refused or ended by itself."""
    device = _quiet(_fakes._make_device_with_serial_facade())
    try:
        _start_recording(device)
        device.connect()                       # redundant: link still up
        with pytest.raises(RuntimeError, match=_REFUSED):
            device.apply_network_configuration()
        _close(device)
        device.connect()
        device._transport.stream.written.clear()
        with pytest.raises(RuntimeError, match=_REFUSED):
            device.apply_network_configuration()
        assert device._transport.stream.written == []
        device.stop_streaming()
        assert not device._is_streaming
        device.apply_network_configuration()
        assert _APPLY in _written(device)
    finally:
        _close(device)


def test_apply_goes_through_after_stop_sd_card_logging():
    device = _quiet(_fakes._make_device_with_serial_facade())
    try:
        _start_recording(device)
        device.stop_sd_card_logging()
        device._transport.stream.written.clear()
        device.apply_network_configuration()
        assert _APPLY in _written(device)
    finally:
        _close(device)


def test_update_still_stops_a_running_stream_and_applies():
    """update_network_configuration() has no refusal: as on main it stops a
    running stream first and sends its own APPLY 1."""
    device = _quiet(_fakes._make_device_with_serial_facade())
    try:
        _start_recording(device)
        device._transport.stream.written.clear()
        device.update_network_configuration(_cfg())
        lines = _lines(device)
        assert b"SYSTem:STReam:STOP" in lines, lines
        assert b"SYSTem:COMMunicate:LAN:APPLY 1" in lines, lines
        assert not device._is_streaming
    finally:
        _close(device)


def test_enabling_sd_without_a_stream_is_not_refused():
    """enable_sd_card_logging() starts nothing: the apply goes through."""
    device = _quiet(_fakes._make_device_with_serial_facade())
    try:
        device.enable_sd_card_logging()
        assert device._is_logging_to_sd and not device._is_streaming
        device.apply_network_configuration()
        assert _APPLY in _written(device)
    finally:
        _close(device)


def test_apply_after_the_link_dropped_mid_recording_says_not_connected():
    """The streaming flag outlives a dropped link: apply must report the
    device as not connected, as it did before the guard."""
    from daqifi.exceptions import DeviceNotConnectedError
    device = _quiet(_fakes._make_device_with_serial_facade())
    _start_recording(device)
    _close(device)
    assert device._is_streaming and not device.is_connected
    with pytest.raises(DeviceNotConnectedError):
        device.apply_network_configuration()


def test_a_stream_over_wifi_is_not_refused():
    """The refusal is for USB only, as before this change over WiFi."""
    device = _quiet(_fakes._make_device_with_serial_facade(usb=False))
    try:
        assert not device.is_usb_connection
        device._is_streaming = True
        device.apply_network_configuration()
        assert _APPLY in _written(device)
    finally:
        _close(device)


def test_apply_goes_through_after_initialize_stopped_the_stream():
    """Round 4: initialize()'s send sequence starts with SYSTem:STReam:STOP,
    so after a reconnect and initialize no stream runs and the apply must
    not be refused on a stale flag."""
    device = _quiet(_fakes._make_device_with_serial_facade())
    try:
        _start_plain_stream(device)
        _close(device)
        device.connect()
        with pytest.raises(RuntimeError, match=_REFUSED):
            device.apply_network_configuration()
        device._initialize_send_sequence()     # what initialize() sends
        assert b"SYSTem:STReam:STOP" in _lines(device)
        assert not device._is_streaming
        device._transport.stream.written.clear()
        device.apply_network_configuration()
        assert _APPLY in _written(device)
    finally:
        _close(device)
