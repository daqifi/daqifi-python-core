"""Sends the values of a Nyquist to an MQTT broker.

Home Assistant finds the board and its inputs by itself, and any other program
that knows MQTT, such as Node-RED, can read the same topics. ``docs/mqtt.md`` is
the guide. It needs one more package: ``pip install "daqifi[mqtt]"``.

The board must be on USB. One stream runs all the time: an analog value is the
mean of all samples since the one before, and a digital input that changes is sent
within a quarter of a second.
"""

import argparse
import configparser
import json
import logging
import math
import os
import queue
import re
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from google.protobuf.message import DecodeError

from ._internal import scpi_commands
from ._internal.analog_mask import mask_fits, mask_positions
from ._internal.proto.DaqifiOutMessage_pb2 import DaqifiOutMessage
from .device import NyquistDevice
from .devices import AnalogChannel, DaqifiDeviceFactory
from .discovery import DeviceFinder
from .exceptions import ConnectionError as DAQiFiConnectionError
from .exceptions import DAQiFiError, DeviceVerificationError
from .transport import OpenSerialTransport
from .version import __version__

log = logging.getLogger("daqifi.mqtt")

#: Samples a second. The hum of the mains must not look like a slow signal, and at
#: this rate 50 Hz, 60 Hz and their harmonics show as 10 Hz or more, which a mean
#: over some seconds takes out.
SAMPLE_RATE = 110
#: How often the digital inputs are looked at, in seconds.
DIGITAL_EVERY = 0.25
#: A board that sends nothing for so many seconds is gone.
SILENCE = 5.0
#: How long to wait before looking for a board again.
RETRY_EVERY = 5.0

BUSY = (
    "The board is recording or sending samples for another program, and that goes first. When it is done, this "
    "program starts by itself. If no other program uses the board, it can be an old stream of this one. Then "
    "restart the board: pull the USB cable and hold the button until the light goes out. Or set take_over = yes in "
    "[board].")

OTHER_BOARD = (
    "This is not the board that this program started with, so it is left alone. Plug the first one in again, or "
    "start this program again to use this one.")

#: What Home Assistant calls a quantity, for the units that leave no doubt.
CLASSES = {
    "V": "voltage", "mV": "voltage", "A": "current", "mA": "current",
    "W": "power", "kW": "power", "Hz": "frequency", "°C": "temperature", "°F": "temperature",
    "Pa": "pressure", "hPa": "pressure", "kPa": "pressure", "bar": "pressure",
    "mbar": "pressure", "psi": "pressure", "lx": "illuminance",
}

EXAMPLE = """\
[mqtt]
host = homeassistant.local
port = 1883
username = daqifi
# Or leave the password out, and set DAQIFI_MQTT_PASSWORD.
password =
# yes for a broker with TLS, usually on port 8883.
tls = no

[board]
name = Greenhouse
# auto finds the board when there is only one. Or a port, such as /dev/ttyACM0 or COM3.
port = auto
# The name of the board in the topics. Without it, that is the serial number.
id = greenhouse
# Seconds between two readings of the analog inputs.
every = 10
# yes only when no other program uses this board. Then a stream that a killed run of
# this program left behind is ended, and it goes on without you.
take_over = no

# One section for each input. An LM35 gives 10 mV for each degree.
[AI0]
name = Air temperature
unit = °C
scale = 100
offset = 0

# Without a unit, the value is the voltage.
[AI1]
name = Battery

[DIO3]
name = Door
# What kind of thing it is, for the icon and the words in Home Assistant.
class = door

# A switch. It turns the output on and off, and it is off when the board starts.
# [DIO5]
# name = Fan
# output = yes
"""


class SettingsError(ValueError):
    """The settings file can't be used. The message says what to change."""


class BoardNotReady(Exception):
    """No board can be used now. The message says why."""


@dataclass(frozen=True)
class Channel:
    """One input or output of the board."""

    kind: str  # "ai", "di" or "do"
    index: int
    name: str
    unit: str = "V"
    scale: float = 1.0
    offset: float = 0.0
    device_class: Optional[str] = None
    inverted: bool = False

    @property
    def key(self) -> str:
        """The name of the channel in a topic."""
        return f"ai{self.index}" if self.kind == "ai" else f"dio{self.index}"


@dataclass(frozen=True)
class Settings:
    host: str
    channels: Tuple[Channel, ...]
    port: int = 1883
    username: Optional[str] = None
    password: Optional[str] = field(default=None, repr=False)
    tls: bool = False
    discovery_prefix: str = "homeassistant"
    board_name: str = "DAQiFi"
    board_port: str = "auto"
    board_id: Optional[str] = None
    every: float = 10.0
    take_over: bool = False


_KEYS = {
    "mqtt": {"host", "port", "username", "password", "tls", "discovery_prefix"},
    "board": {"name", "port", "id", "every", "take_over"},
    "ai": {"name", "unit", "scale", "offset", "class"},
    "di": {"name", "class", "inverted", "output"},
    "do": {"name", "output"},
}


def read_settings(text: str, environment: Mapping[str, str] = os.environ) -> Settings:
    """Reads the text of a settings file.

    Raises:
        SettingsError: with the section and the name of what is wrong.
    """
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string(text)
    except configparser.Error as exc:
        raise SettingsError(str(exc).replace("\n", " ")) from exc

    channels: List[Channel] = []
    for title in parser.sections():
        section = parser[title]
        kind = title.lower()
        if kind not in ("mqtt", "board"):
            channels.append(_channel(title, section))
            kind = channels[-1].kind
        unknown = sorted(set(section) - _KEYS[kind])
        if unknown:
            raise SettingsError(
                f"[{title}] has {', '.join(unknown)}, which it doesn't know. It knows {', '.join(sorted(_KEYS[kind]))}.")

    mqtt = parser["mqtt"] if "mqtt" in parser else {}
    board = parser["board"] if "board" in parser else {}
    if not mqtt.get("host"):
        raise SettingsError("[mqtt] needs a host: the name or the address of the broker.")
    if not channels:
        raise SettingsError("The file has no input. Add a section such as [AI0] or [DIO3].")
    keys = [c.key for c in channels]
    if len(set(keys)) < len(keys):
        raise SettingsError("An input has two sections.")
    board_id = board.get("id") or None
    if board_id and not re.fullmatch(r"[A-Za-z0-9_-]+", board_id):
        raise SettingsError("[board] id can have letters, digits, - and _.")
    return Settings(
        host=mqtt["host"],
        port=_integer(mqtt, "port", 1883, 1, 65535),
        username=mqtt.get("username") or None,
        password=mqtt.get("password") or environment.get("DAQIFI_MQTT_PASSWORD") or None,
        tls=_yes(mqtt, "tls"),
        discovery_prefix=mqtt.get("discovery_prefix") or "homeassistant",
        board_name=board.get("name") or "DAQiFi",
        board_port=board.get("port") or "auto",
        board_id=board_id,
        every=_number(board, "every", 10.0, 2.0),
        take_over=_yes(board, "take_over"),
        channels=tuple(sorted(channels, key=lambda c: (c.kind, c.index))),
    )


def _channel(title: str, section: Any) -> Channel:
    match = re.fullmatch(r"(AI|DIO)(\d{1,2})", title, re.I)
    if not match or int(match.group(2)) > 15:
        raise SettingsError(f"[{title}] is not an input. They are [AI0] to [AI15] and [DIO0] to [DIO15].")
    index = int(match.group(2))
    name = section.get("name") or title.upper()
    if match.group(1).upper() == "AI":
        unit = section.get("unit") or "V"
        return Channel(
            "ai", index, name, unit, _number(section, "scale", 1.0), _number(section, "offset", 0.0),
            section.get("class") or CLASSES.get(unit))
    if _yes(section, "output"):
        return Channel("do", index, name)
    return Channel("di", index, name, device_class=section.get("class") or None, inverted=_yes(section, "inverted"))


def _yes(section: Any, key: str) -> bool:
    text = (section.get(key) or "no").strip().lower()
    if text not in configparser.ConfigParser.BOOLEAN_STATES:
        raise SettingsError(f"{key} = {text} must be yes or no.")
    return configparser.ConfigParser.BOOLEAN_STATES[text]


def _number(section: Any, key: str, default: float, lowest: float = -math.inf) -> float:
    text = section.get(key)
    try:
        value = float(text) if text else default
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value < lowest:
        least = f" of at least {lowest:g}" if math.isfinite(lowest) else ""
        raise SettingsError(f"{key} = {text} must be a number{least}, such as 0.5.")
    return value


def _integer(section: Any, key: str, default: int, lowest: int, highest: int) -> int:
    value = _number(section, key, default)
    if value != int(value) or not lowest <= value <= highest:
        raise SettingsError(f"{key} must be a whole number from {lowest} to {highest}.")
    return int(value)


def _decimals(scale: float) -> int:
    """How many decimals show the smallest step of an input, which is about 1 mV."""
    step = abs(scale) * 0.001
    return min(6, max(0, math.ceil(-math.log10(step) - 1e-9))) if step else 0


def _can_be_left_over(link: Any, serial_number: Optional[str]) -> bool:
    """Whether the stream that pours into this open port can be one that this program started.

    A board with a battery goes on with its stream when the cable is out or the
    program is killed. That stream has the rate of this program, and it goes to USB
    alone: one that also goes to the SD card is a recording. This is no proof,
    because another program can use the same rate. So it is asked only with
    ``take_over``. The firmware answers both queries during a stream.

    Args:
        link: the port, before anything else is written to it.
        serial_number: the board that it must be, or None for any.
    """
    def listen(seconds: float) -> bytes:
        end = time.monotonic() + seconds
        data = b""
        while time.monotonic() < end:
            data += link.read(link.in_waiting or 1)
        return data

    listen(0.5)  # what waited in the buffers would count as faster
    started = time.monotonic()
    rate = _split(listen(2.0))[0] / (time.monotonic() - started)
    if abs(rate - SAMPLE_RATE) > SAMPLE_RATE * 0.05:
        return False
    link.write(b"SYSTem:STReam:INTerface?\r\n")
    if re.findall(rb"(?<![0-9])([0-9])\r\n", _split(listen(1.0))[1]) != [b"0"]:
        return False
    if serial_number is None:
        return True
    link.write(b"*IDN?\r\n")
    # In hex there, and decimal in the metadata.
    found = re.findall(rb"DAQiFi,[^,\r\n]*,([0-9A-Fa-f]+),[^\r\n]*\r\n", _split(listen(1.0))[1])
    if len(found) != 1:
        return False
    if int(found[0], 16) != int(serial_number):
        raise BoardNotReady(OTHER_BOARD)
    return True


def _split(data: bytes) -> Tuple[int, bytes]:
    """The number of samples in a stream, and the bytes between them, which are text."""
    count, at, text = 0, 0, b""
    while at < len(data):
        # A length of one or two bytes, and then the time stamp, which is field 1.
        size, start = data[at], at + 1
        if size > 127 and start < len(data):
            size, start = size & 127 | data[start] << 7, start + 1
        if 4 <= size <= 512 and data[start:start + 1] == b"\x08" and start + size <= len(data):
            try:
                DaqifiOutMessage.FromString(data[start:start + size])
                count, at = count + 1, start + size
                continue
            except DecodeError:
                pass
        text += data[at:at + 1]
        at += 1
    return count, text


class Board:
    """The board on USB, with its channels set up as the settings say, and a stream that runs.

    Args:
        settings: the settings file.
        serial_number: the only board that may be used, or None for any. Another
            one is left as it is.
    """

    def __init__(self, settings: Settings, serial_number: Optional[str] = None) -> None:
        self._take_over = settings.take_over
        self._analog = [c for c in settings.channels if c.kind == "ai"]
        self._digital = [c for c in settings.channels if c.kind != "ai"]
        self._lock = threading.Lock()
        self._sums: Dict[int, Tuple[float, int]] = {}
        self._lines: Optional[int] = None
        self._last_sample = time.monotonic()
        port = settings.board_port if settings.board_port != "auto" else self._find()
        self.serial_number, link = self._prepare(port, serial_number)
        # On the port that is open, because the factory stops whatever runs on the
        # board. Opened again by its name, the port could lead to another board.
        self._device = DaqifiDeviceFactory._connect_with_transport(OpenSerialTransport(link), "DaqifiDevice", None, True)
        try:
            metadata = self._device.metadata
            if str(metadata.serial_number) != self.serial_number:
                raise BoardNotReady("The board did not describe itself.")
            self.firmware = str(metadata.firmware_version)
            self._inputs = [c for c in self._device.channels if isinstance(c, AnalogChannel)]
            highest = max((c.index for c in self._analog), default=0)
            if highest >= len(self._inputs):
                raise BoardNotReady(f"This board has the inputs AI0 to AI{len(self._inputs) - 1}, not AI{highest}.")
            self._device.add_message_received(lambda args: self._on_frame(args.message.data))
            self._device.send(scpi_commands.enable_adc_channels(str(sum(1 << c.index for c in self._analog))))
            self._device.send(scpi_commands.enable_dio_ports() if self._digital else scpi_commands.disable_dio_ports())
            self._device.streaming_frequency = SAMPLE_RATE
            self._last_sample = time.monotonic()
            self._device.start_streaming()
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _find() -> str:
        found = DeviceFinder.discover()
        if not found:
            raise BoardNotReady("No board found. Is its USB cable plugged in, and is another program using it?")
        if len(found) > 1:
            raise BoardNotReady(
                f"There are {len(found)} boards. Set port in [board] to one of: {', '.join(b.port for b in found)}.")
        return found[0].port

    def _prepare(self, port: str, serial_number: Optional[str]) -> Tuple[str, Any]:
        """What must happen before a stream runs, with commands that the board confirms.

        Returns the serial number of the board, and its port, which is still open.

        DaqifiDeviceFactory stops whatever the board is doing. This looks first,
        because a recording on the SD card must not end for a dashboard.
        """
        try:
            device = NyquistDevice.connect(port)
        except DAQiFiConnectionError as exc:
            # A fast stream can also hide the identity, and connect() then says so
            # with another error than StreamRunningError. Both have this mark.
            if not getattr(exc, "session_stream_pouring", False):
                raise
            if not self._take_over:
                raise BoardNotReady(BUSY) from None
            try:
                # On the same open port, so that it is still this stream and this board.
                device = NyquistDevice.connect(
                    port, stop_running=True, verify=lambda link: _can_be_left_over(link, serial_number))
            except DeviceVerificationError:
                raise BoardNotReady(BUSY) from None
            log.info("Ended a stream that an earlier run of this program left behind.")
        with device:
            # Not False: when the state can't be read, something may be running.
            if device.session_active is not False:
                raise BoardNotReady(BUSY)
            found = str(device.metadata.serial_number or device.refresh_metadata().serial_number)
            if not found:
                raise BoardNotReady("The board did not give its serial number.")
            if serial_number is not None and found != serial_number:
                raise BoardNotReady(OTHER_BOARD)
            self.model = device.model
            for channel in self._digital:
                line = device.digital_io[channel.index]
                output = channel.kind == "do"
                if (line.direction == "output") == output:
                    continue
                line.direction = "output" if output else "input"
                if output:
                    # The line may have a level from before that nobody knows here.
                    line.state = False
            return found, device._detach_port()

    def _on_frame(self, frame: Any) -> None:
        """One tick of the stream, on the thread that reads the port."""
        values = list(frame.analog_in_data_float) or list(frame.analog_in_data)
        volts: Dict[int, float] = {}
        if values:
            mask = frame.analog_in_data_mask
            if mask and mask_fits(mask, len(values), len(self._analog)):
                places = mask_positions(mask)
            elif not mask and len(values) == len(self._analog):
                places = list(range(len(values)))
            else:
                return  # Which inputs these are can't be told.
            for place, value in zip(places, values):
                index = self._analog[place].index
                volts[index] = value if frame.analog_in_data_float else self._to_volts(index, value)
        with self._lock:
            for index, value in volts.items():
                total, count = self._sums.get(index, (0.0, 0))
                self._sums[index] = total + value, count + 1
            if frame.digital_data:
                self._lines = int.from_bytes(frame.digital_data, "little")
            if volts or frame.digital_data:
                self._last_sample = time.monotonic()

    def _to_volts(self, index: int, raw: float) -> float:
        c = self._inputs[index]
        return raw / c.resolution * c.port_range * c.calibration_m * c.internal_scale_m + c.calibration_b

    def read_analog(self) -> Dict[str, float]:
        """The mean of each analog input since the last call, in its unit."""
        with self._lock:
            sums, self._sums = self._sums, {}
        return {
            c.key: sums[c.index][0] / sums[c.index][1] * c.scale + c.offset
            for c in self._analog if c.index in sums
        }

    def read_digital(self) -> Dict[str, bool]:
        with self._lock:
            lines = self._lines
        return {} if lines is None else {c.key: bool(lines >> c.index & 1) != c.inverted for c in self._digital}

    def check(self) -> None:
        """Raises BoardNotReady when no samples come any more."""
        if time.monotonic() - self._last_sample > SILENCE:
            raise BoardNotReady("The board sends nothing any more. Is its USB cable plugged in?")

    def switch(self, channel: Channel, on: bool) -> None:
        self._device.send(scpi_commands.set_dio_port_state(channel.index, on))

    def close(self) -> None:
        # The cable can be out, so each step may fail.
        for step in (self._device.stop_streaming, self._device.close):
            try:
                step()
            except Exception as exc:
                log.debug("Closing the board: %s", exc)


class Bridge:
    """Reads the board, and publishes what it reads.

    ``client`` is a ``paho.mqtt.client.Client``, or anything with its
    ``publish``, ``subscribe`` and ``will_set``.
    """

    def __init__(self, settings: Settings, client: Any, open_board: Callable[[Settings, Optional[str]], Any] = Board) -> None:
        self._settings = settings
        self._client = client
        self._open_board = open_board
        self._board: Optional[Any] = None
        self._id = settings.board_id
        # The board that the topics and the switches are for, whatever its name in them.
        self._serial_number: Optional[str] = None
        # From the thread of the client to the one that owns the board.
        self._commands: "queue.Queue[Tuple[Channel, bool]]" = queue.Queue()
        self._stopping = threading.Event()
        self._greet = threading.Event()
        self._wake = threading.Event()
        self._last_problem = ""
        client.on_connect = self._on_connect
        client.on_message = self._on_message

    # ---- topics ----

    @property
    def base(self) -> str:
        return f"daqifi/{self._id}"

    @property
    def _birth(self) -> str:
        """Home Assistant says here when it has started."""
        return f"{self._settings.discovery_prefix}/status"

    def discovery(self, board: Any) -> Tuple[str, str]:
        """The topic and the message that describe the board to Home Assistant."""
        components: Dict[str, Dict[str, Any]] = {}
        # Home Assistant removes an entity when it gets its platform and nothing
        # else, so an input that left the settings file leaves there too.
        for index in range(16):
            components[f"ai{index}"] = {"platform": "sensor"}
            components[f"dio{index}"] = {"platform": "binary_sensor"}
            components[f"dio{index}_switch"] = {"platform": "switch"}
        for channel in self._settings.channels:
            entity: Dict[str, Any] = {"name": channel.name, "state_topic": f"{self.base}/{channel.key}"}
            key = channel.key
            if channel.kind == "ai":
                entity.update(
                    unit_of_measurement=channel.unit, state_class="measurement",
                    # Home Assistant would show whole volts.
                    suggested_display_precision=_decimals(channel.scale),
                    # Three readings missed, and the value is not current any more.
                    expire_after=math.ceil(3 * self._settings.every + 5))
            elif channel.kind == "do":
                key += "_switch"
                entity["command_topic"] = f"{self.base}/{channel.key}/set"
            if channel.device_class:
                entity["device_class"] = channel.device_class
            entity["unique_id"] = f"daqifi_{self._id}_{key}"
            components[key].update(entity)
        payload = {
            "device": {
                "identifiers": [f"daqifi_{self._id}"], "name": self._settings.board_name,
                "manufacturer": "DAQiFi", "model": f"Nyquist {board.model[-1:]}", "sw_version": board.firmware,
            },
            "origin": {
                "name": "daqifi-python-core", "sw_version": __version__,
                "support_url": "https://github.com/daqifi/daqifi-python-core",
            },
            "availability_topic": f"{self.base}/status",
            "components": components,
        }
        return f"{self._settings.discovery_prefix}/device/daqifi_{self._id}/config", json.dumps(payload)

    # ---- the thread of the client ----

    def _on_connect(self, client: Any, userdata: Any, flags: Any, reason: Any, properties: Any = None) -> None:
        if getattr(reason, "is_failure", False):
            log.error("The broker refused the connection: %s", reason)
            return
        log.info("Connected to the broker")
        # A session of the broker can be gone after a pause, and the subscriptions with it.
        self._greet.set()

    def _on_message(self, client: Any, userdata: Any, message: Any) -> None:
        if message.topic == self._birth:
            if message.payload == b"online":
                self._greet.set()
            return
        for channel in self._settings.channels:
            if channel.kind != "do" or message.topic != f"{self.base}/{channel.key}/set":
                continue
            # A stored command can be from last week. Only a new one may switch an output.
            if message.retain:
                log.warning("Ignored a stored command on %s", message.topic)
            elif message.payload in (b"ON", b"OFF"):
                self._commands.put((channel, message.payload == b"ON"))
                self._wake.set()
            else:
                log.warning("Ignored a command that is not ON or OFF on %s", message.topic)

    # ---- the thread that owns the board ----

    @property
    def is_stopping(self) -> bool:
        return self._stopping.is_set()

    def stop(self) -> None:
        self._stopping.set()
        self._wake.set()

    def run(self, connect: Callable[[], None] = lambda: None) -> None:
        """Runs until :meth:`stop`.

        Args:
            connect: called once, when the board and so the topic for the last
                will are known. It connects the client.
        """
        connected = False
        try:
            while not self._stopping.is_set():
                try:
                    self._board = self._open_board(self._settings, self._serial_number)
                    self._serial_number = self._board.serial_number
                    if self._id is None:
                        self._id = self._board.serial_number
                    if not connected:
                        self._client.will_set(f"{self.base}/status", "offline", qos=1, retain=True)
                        connect()
                        connected = True
                    log.info("Reading %s, firmware %s", self._settings.board_name, self._board.firmware)
                    self._last_problem = ""
                    self._serve(self._board)
                except (BoardNotReady, DAQiFiError, OSError, TimeoutError, RuntimeError) as exc:
                    self._report(exc)
                finally:
                    if self._board is not None:
                        self._board.close()
                        self._board = None
                        if connected:
                            self._client.publish(f"{self.base}/status", "offline", qos=1, retain=True)
                self._stopping.wait(RETRY_EVERY)
        finally:
            self._stopping.set()

    def _report(self, problem: Exception) -> None:
        # Once, and not again every five seconds while the cable is out.
        text = str(problem) or type(problem).__name__
        if text != self._last_problem:
            log.warning("%s Trying again every %g s.", text if text.endswith((".", "?", ")")) else text + ".", RETRY_EVERY)
            self._last_problem = text

    def _serve(self, board: Any) -> None:
        # A command from while the board was away is not for the board as it is now.
        self._drop_commands()
        self._greet.set()
        analog: Dict[str, float] = {}
        digital: Dict[str, bool] = {}
        # One second has enough samples for the first values.
        due = time.monotonic() + 1
        while not self._stopping.is_set():
            board.check()
            self._obey(board)
            now = board.read_digital()
            changed = {key: on for key, on in now.items() if digital.get(key) != on}
            digital = now
            self._publish(changed)
            if time.monotonic() >= due:
                due = max(due + self._settings.every, time.monotonic())
                analog = board.read_analog()
                self._publish(analog)
                # The digital values too, for a program that joined after the last change.
                self._publish(digital)
            if self._greet.is_set():
                self._greet.clear()
                self._introduce(board)
                self._publish(analog)
                self._publish(digital)
            # Until the next look at the inputs, or until a command comes.
            self._wake.wait(DIGITAL_EVERY)
            self._wake.clear()

    def _introduce(self, board: Any) -> None:
        self._client.subscribe(self._birth, qos=1)
        for channel in self._settings.channels:
            if channel.kind == "do":
                self._client.subscribe(f"{self.base}/{channel.key}/set", qos=1)
        topic, payload = self.discovery(board)
        self._client.publish(topic, payload, qos=1)
        self._client.publish(f"{self.base}/status", "online", qos=1, retain=True)

    def _publish(self, values: Mapping[str, Any]) -> None:
        for key, value in values.items():
            text = ("ON" if value else "OFF") if isinstance(value, bool) else f"{value:.6g}"
            self._client.publish(f"{self.base}/{key}", text)

    def _obey(self, board: Any) -> None:
        while True:
            try:
                channel, on = self._commands.get_nowait()
            except queue.Empty:
                return
            board.switch(channel, on)
            # An automation can send the same command with each reading.
            changes = board.read_digital().get(channel.key) != on
            log.log(logging.INFO if changes else logging.DEBUG, "%s: %s", channel.name, "on" if on else "off")

    def _drop_commands(self) -> None:
        while not self._commands.empty():
            self._commands.get_nowait()


def main(arguments: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="daqifi-mqtt", description="Sends the values of a Nyquist on USB to Home Assistant and other MQTT programs.")
    parser.add_argument("settings", nargs="?", help="the settings file")
    parser.add_argument("--example", action="store_true", help="print a settings file to start from")
    parser.add_argument("-v", "--verbose", action="store_true", help="say more")
    options = parser.parse_args(arguments)
    if options.example:
        print(EXAMPLE, end="")
        return 0
    if not options.settings:
        parser.error("name the settings file, or use --example to get one")
    logging.basicConfig(
        level=logging.DEBUG if options.verbose else logging.INFO, format="%(asctime)s %(message)s", stream=sys.stderr)
    logging.getLogger("daqifi").setLevel(logging.DEBUG if options.verbose else logging.WARNING)
    log.setLevel(logging.DEBUG if options.verbose else logging.INFO)
    try:
        with open(options.settings, encoding="utf-8") as file:
            settings = read_settings(file.read())
    except (OSError, UnicodeDecodeError, SettingsError) as exc:
        print(f"{options.settings}: {exc}", file=sys.stderr)
        return 2
    try:
        import paho.mqtt.client as paho
    except ImportError:
        print('MQTT needs one more package: pip install "daqifi[mqtt]"', file=sys.stderr)
        return 2

    client = paho.Client(paho.CallbackAPIVersion.VERSION2)
    if settings.username:
        client.username_pw_set(settings.username, settings.password)
    if settings.tls:
        client.tls_set()
    bridge = Bridge(settings, client)

    def connect() -> None:
        # connect_async tries again by itself, also when the broker isn't there yet.
        client.connect_async(settings.host, settings.port, keepalive=30)
        client.loop_start()

    client.on_connect_fail = lambda *_: log.warning("No answer from the broker at %s. Trying again.", settings.host)
    client.on_disconnect = lambda c, u, f, reason, p: (
        None if bridge.is_stopping else log.warning("The connection to the broker ended: %s", reason))
    _stop_on_signals(bridge)
    try:
        bridge.run(connect)
    finally:
        # The last "offline" must be on its way before the connection closes.
        client.disconnect()
        client.loop_stop()
    return 0


def _stop_on_signals(bridge: Bridge) -> None:
    import signal

    for name in ("SIGINT", "SIGTERM"):
        signal.signal(getattr(signal, name), lambda *_: bridge.stop())


if __name__ == "__main__":
    sys.exit(main())
