"""#321: apply_network_configuration() must send LAN:ENAbled 1 right before
LAN:APPLY.

Over USB, an SD operation sends ENAbled 0 and restores it only afterwards
(and not at all when the connection has dropped), and a recording leaves
it at 0 until stop_sd_card_logging(). On firmware that honours the enable
flag (daqifi-nyquist-firmware#945), an APPLY at ENAbled 0 switches the
radio off, so a user setting WiFi up would turn it off instead.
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


def _refused_while_recording(call):
    """Start a recording over USB, then make the network call: it must raise
    before sending anything and leave the recording as it was."""
    device = _fakes._make_device_with_serial_facade()
    try:
        device._WIFI_MODULE_RESTART_DELAY_S = 0.0
        device._SD_INTERFACE_SETTLE_DELAY_S = 0.0
        assert device.is_usb_connection
        device.start_sd_card_logging(file_name="run.bin")
        assert device._is_logging_to_sd
        device._transport.stream.written.clear()
        with pytest.raises(RuntimeError, match="logging to SD card over USB"):
            call(device)
        assert device._transport.stream.written == []
        assert device._is_logging_to_sd
    finally:
        try:
            device.disconnect()
        except Exception:                                         # noqa: BLE001
            pass


def test_apply_is_refused_while_this_connections_usb_recording_runs():
    """On firmware before v3.10.0 (no mid-stream gate) ENAbled 1 + APPLY
    would restart the WiFi module during the recording."""
    _refused_while_recording(lambda d: d.apply_network_configuration())


def test_update_is_refused_while_this_connections_usb_recording_runs():
    """update_network_configuration sends the SD disable and ENAbled 1
    (prepare_lan_interface): on firmware before v3.10.0 that can end the
    recording."""
    _refused_while_recording(lambda d: d.update_network_configuration(
        NetworkConfiguration(ssid="AP", mode=WifiMode.EXISTING_NETWORK,
                             security_type=WifiSecurityType.WPA_PSK_PHRASE,
                             password="pw")))


def _cfg():
    return NetworkConfiguration(ssid="AP", mode=WifiMode.EXISTING_NETWORK,
                                security_type=WifiSecurityType.WPA_PSK_PHRASE,
                                password="pw")


@pytest.mark.parametrize("call", ["apply", "update"])
def test_enabling_sd_without_a_recording_is_not_refused(call):
    """enable_sd_card_logging() sets the logging flag but starts nothing and
    sends no ENAbled 0: a network change then goes through as before."""
    device = _fakes._make_device_with_serial_facade()
    try:
        device._WIFI_MODULE_RESTART_DELAY_S = 0.0
        device._SD_INTERFACE_SETTLE_DELAY_S = 0.0
        device.enable_sd_card_logging()
        assert device._is_logging_to_sd and not device._is_streaming
        if call == "apply":
            device.apply_network_configuration()
        else:
            device.update_network_configuration(_cfg())
        assert b"SYSTem:COMMunicate:LAN:APPLY" in b"".join(
            device._transport.stream.written)
    finally:
        try:
            device.disconnect()
        except Exception:                                         # noqa: BLE001
            pass


def test_apply_after_the_link_dropped_mid_recording_says_not_connected():
    """A recording's flag outlives a dropped link: apply must report the
    device as not connected, as it did before the guard, not the recording."""
    from daqifi.exceptions import DeviceNotConnectedError
    device = _fakes._make_device_with_serial_facade()
    device._WIFI_MODULE_RESTART_DELAY_S = 0.0
    device._SD_INTERFACE_SETTLE_DELAY_S = 0.0
    device.start_sd_card_logging(file_name="run.bin")
    try:
        device.disconnect()
    except Exception:                                             # noqa: BLE001
        pass
    assert device._is_logging_to_sd and not device.is_connected
    with pytest.raises(DeviceNotConnectedError):
        device.apply_network_configuration()


def _quiet(device):
    device._WIFI_MODULE_RESTART_DELAY_S = 0.0
    device._SD_INTERFACE_SETTLE_DELAY_S = 0.0
    return device


def _close(device):
    try:
        device.disconnect()
    except Exception:                                             # noqa: BLE001
        pass


def test_a_stream_started_after_enabling_sd_is_a_recording_and_refused():
    """The firmware decides SD logging at START: enable, then start, records."""
    device = _quiet(_fakes._make_device_with_serial_facade())
    try:
        device.enable_sd_card_logging()
        device.start_streaming()
        device._transport.stream.written.clear()
        with pytest.raises(RuntimeError, match="logging to SD card over USB"):
            device.apply_network_configuration()
        assert device._transport.stream.written == []
    finally:
        _close(device)


def test_enabling_sd_after_a_stream_started_is_not_refused():
    """A stream started before SD was enabled does not record (the firmware
    decides at START), so the network change goes through as before."""
    device = _quiet(_fakes._make_device_with_serial_facade())
    try:
        device.start_streaming()
        device.enable_sd_card_logging()
        device.update_network_configuration(_cfg())
        assert b"SYSTem:COMMunicate:LAN:APPLY" in b"".join(
            device._transport.stream.written)
    finally:
        _close(device)


def test_a_recording_stays_refused_across_a_reconnect():
    """Round 3 #0: the firmware keeps recording when the port closes, so a
    reconnect (or a redundant connect() on a live link) does not end the
    refusal; only stop_sd_card_logging() does."""
    device = _quiet(_fakes._make_device_with_serial_facade())
    try:
        device.start_sd_card_logging(file_name="run.bin")
        device.connect()                       # redundant: link still up
        device._transport.stream.written.clear()
        with pytest.raises(RuntimeError, match="logging to SD card over USB"):
            device.apply_network_configuration()
        _close(device)
        device.connect()
        device._transport.stream.written.clear()
        with pytest.raises(RuntimeError, match="logging to SD card over USB"):
            device.update_network_configuration(_cfg())
        assert device._transport.stream.written == []
        device.stop_sd_card_logging()
        device.apply_network_configuration()
        assert b"SYSTem:COMMunicate:LAN:APPLY" in b"".join(
            device._transport.stream.written)
    finally:
        _close(device)


def test_a_stream_started_after_prepare_sd_interface_is_refused():
    """Round 3 #1: prepare_sd_interface() enables SD on the board too, so a
    START after it records, as after enable_sd_card_logging()."""
    device = _quiet(_fakes._make_device_with_serial_facade())
    try:
        device.prepare_sd_interface()
        device.set_sd_logging_file_name("run.bin")
        device.start_streaming()
        device._transport.stream.written.clear()
        with pytest.raises(RuntimeError, match="logging to SD card over USB"):
            device.apply_network_configuration()
        assert device._transport.stream.written == []
    finally:
        _close(device)


def test_a_stream_after_the_sd_interface_was_handed_back_is_not_refused():
    """prepare_lan_interface() disables SD again, so a later START does not
    record and the network change goes through."""
    device = _quiet(_fakes._make_device_with_serial_facade())
    try:
        device.prepare_sd_interface()
        device.prepare_lan_interface()
        device.start_streaming()
        device.apply_network_configuration()
        assert b"SYSTem:COMMunicate:LAN:APPLY" in b"".join(
            device._transport.stream.written)
    finally:
        _close(device)


def test_a_recording_over_wifi_is_not_refused():
    """The refusal is for USB, where the recording holds LAN:ENAbled 0."""
    device = _quiet(_fakes._make_device_with_serial_facade(usb=False))
    try:
        assert not device.is_usb_connection
        device._is_logging_to_sd = True
        device._is_streaming = True
        device._sd_recording = True
        device.apply_network_configuration()
        assert b"SYSTem:COMMunicate:LAN:APPLY" in b"".join(
            device._transport.stream.written)
    finally:
        _close(device)
