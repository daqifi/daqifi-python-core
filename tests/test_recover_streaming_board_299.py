"""daqifi-python-core #299: recovering a board that is already streaming.

Firmware v3.10.0 refuses every command not tagged stream-safe with -221
while a session runs (daqifi-nyquist-firmware#1353). The stop commands are
stream-safe; SYSTem:ECHO is not. So the stop must reach the board before the
echo setter, or the echo setter is refused on a board left streaming.
"""
import importlib.util
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "portomatic-generated"))

from daqifi.devices import DaqifiStreamingDevice  # noqa: E402


def _load_fakes():
    path = os.path.join(os.path.dirname(__file__), "portomatic-generated",
                        "test_devices.py")
    spec = importlib.util.spec_from_file_location("_pc299_devices_fakes", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _sent_commands(dev):
    text = b"".join(dev._transport.stream.written).decode("ascii", "replace")
    return [line.strip() for line in text.replace("\r", "\n").split("\n")
            if line.strip()]


def test_initialize_stops_before_it_sets_the_echo():
    fakes = _load_fakes()
    from daqifi.transport import SerialStreamTransport
    dev = DaqifiStreamingDevice(
        name="d", transport=fakes._make_fake_transport(SerialStreamTransport))
    dev.connect()
    try:
        dev.initialize()
        cmds = _sent_commands(dev)
    finally:
        dev.disconnect()      # re-gate #8: no consumer thread outlives it
    stops = [i for i, c in enumerate(cmds)
             if c in ("SYSTem:StopStreamData", "SYSTem:STReam:STOP")]
    echoes = [i for i, c in enumerate(cmds) if c.startswith("SYSTem:ECHO")]
    assert stops and echoes, cmds
    assert stops[0] < echoes[0], (
        "initialize() sent SYSTem:ECHO before the stop; on firmware v3.10.0 "
        "a board left streaming refuses it with -221: %r" % cmds)
    # The stop is the FIRST command, so nothing refused can precede it.
    assert stops[0] == 0, cmds
