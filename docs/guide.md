# Guide

How to do each job with DAQiFi Python. Start with the [README](../README.md). [Update the firmware](firmware-update.md) and
[Home Assistant, Node-RED and MQTT](mqtt.md) have their own pages.

- [Device Discovery](#device-discovery)
- [Context Manager](#context-manager)
- [A Board Already Running a Session](#a-board-already-running-a-session)
- [DAC Control (NQ3 Only)](#dac-control-nq3-only)
- [ADC Configuration](#adc-configuration)
- [Digital I/O](#digital-io)
- [Power Management](#power-management)
- [Data Streaming](#data-streaming)
- [CSV Export](#csv-export)
- [SD Card Operations](#sd-card-operations)
- [Error Queue Inspection](#error-queue-inspection)
- [Multi-NIC WiFi Discovery](#multi-nic-wifi-discovery)
- [Sending while another operation holds the device](#sending-while-another-operation-holds-the-device)
- [API Reference](#api-reference)
- [Architecture](#architecture)
- [Alignment with daqifi-core](#alignment-with-daqifi-core)
- [Known Issues](#known-issues)
- [Troubleshooting](#troubleshooting)

## Device Discovery

```python
from daqifi import DeviceFinder, BoardVariant

# Find all devices
devices = DeviceFinder.discover()

# Find only NQ3 devices
nq3_devices = DeviceFinder.discover(variant=BoardVariant.NQ3)

# Find first available device
device_info = DeviceFinder.discover_first()
```

## Context Manager

```python
from daqifi import NyquistDevice

# Automatic cleanup
with NyquistDevice.connect("/dev/ttyACM0") as device:
    device.power_up()
    device.analog_outputs[0].voltage = 5.0
    # Device automatically disconnects on exit
```

## A Board Already Running a Session

`connect()` never stops a stream or an SD recording on its own (changed in
0.3.0). If a stream is pouring into the port, it writes nothing and raises
`StreamRunningError`; pass `stop_running=True` to stop it (this also ends an
SD recording running with it). On a quiet port it connects and reports what
is running:

```python
from daqifi import NyquistDevice, StreamRunningError

try:
    device = NyquistDevice.connect("/dev/ttyACM0")
except StreamRunningError:
    # Stop it, then confirm: raises ConnectionError if the stop is not confirmed
    device = NyquistDevice.connect("/dev/ttyACM0", stop_running=True)

# session_active: True (e.g. an SD recording), False, or None (unknown)
if device.session_active is not False and want_to_end_it:
    device.stop_session()   # raises CommandError if the stop is not confirmed
```

## DAC Control (NQ3 Only)

```python
# Single channel; an output drives the voltage last set
device.analog_outputs[0].voltage = 5.0

# Multiple channels
device.analog_outputs.set_voltages({
    0: 5.0,
    1: 3.3,
    2: 1.8
})

# Stop driving outputs (there is no DAC enable/disable on current firmware)
device.analog_outputs.set_voltages({0: 0.0, 1: 0.0, 2: 0.0})

# Read back
voltage = device.analog_outputs[0].voltage
```

## ADC Configuration

```python
# Single channel (range is NQ3 only: NQ1/NQ2 have a fixed input range)
device.analog_inputs[0].range = "10V"
device.analog_inputs[0].enabled = True

# Multiple channels
device.analog_inputs.configure_channels(
    channels=[0, 1, 2],
    range="5V",
    enabled=True
)

# Disable all
device.analog_inputs.disable_all()
```

## Digital I/O

```python
# Configure as output
device.digital_io[0].direction = "output"
device.digital_io[0].state = True  # High

# Configure as input
device.digital_io[1].direction = "input"
state = device.digital_io[1].state  # Read input

# Bulk operations
device.digital_io.configure_outputs([0, 1, 2])
device.digital_io.set_states({
    0: True,
    1: False,
    2: True
})

# Read all
states = device.digital_io.read_all()
```

## Power Management

```python
from daqifi import PowerState

# Power up (required for DAC)
device.power_up()

# Check power state
if device.power_state == PowerState.POWERED_UP:
    print("Device fully powered")

# Power down
device.power_down()
```

## Data Streaming

The API supports three streaming formats:
- **JSON** (format=1): Human-readable, fully parsed
- **CSV** (format=2): Efficient line-based format
- **ProtoBuf** (format=0): Binary format for high-throughput

JSON and CSV values are read as the firmware writes them: volts with
decimals by default (voltage precision 1 or more). The firmware writes
integers only at voltage precision 0 (millivolts) or in raw mode (ADC
codes), and the stream doesn't say which, so tell the stream:
`create_stream(..., integer_units="millivolts")` or `"raw"`. Unset, integers
are read as raw codes with a one-time warning. Each sample's `units` says
how its values were read.

```python
import time

# Basic streaming (JSON format)
stream = device.create_stream(channels=[0, 1, 2], sample_rate=1000, format=1)
stream.start()
samples = stream.read(num_samples=100)
stream.stop()

for sample in samples:
    # sample.channels maps channel number to volts
    print(f"Timestamp: {sample.timestamp}, Values: {sample.channels}")

# CSV format streaming
stream = device.create_stream(channels=[0], sample_rate=10, format=2)
stream.start()
samples = stream.read(num_samples=5, timeout=3.0)
stream.stop()

# ProtoBuf format (binary)
stream = device.create_stream(channels=[0], sample_rate=10, format=0)
stream.start()
samples = stream.read(num_samples=5, timeout=3.0)
stream.stop()

# Context manager (automatic start/stop)
with device.create_stream(channels=[0, 1], sample_rate=1000, format=1) as stream:
    samples = stream.read(num_samples=100, timeout=10.0)

# Callback-based streaming
def on_sample(sample):
    print(f"Received: {sample}")

stream = device.create_stream(channels=[0], sample_rate=100, format=1)
stream.start(callback=on_sample)
time.sleep(10)
stream.stop()
```

## CSV Export

Stream samples directly to a CSV file via `daqifi.export.CsvExporter`.
The exporter is decoupled from storage — implement
`daqifi.export.SampleSource` over whatever holds your samples
(in-memory list, SQLite, on-device SD card files, etc.).

```python
from daqifi.export import (
    CsvExporter, CsvExportOptions, ChannelDescriptor, SampleRow, SampleSource,
)

class InMemorySource(SampleSource):
    def __init__(self, channels, samples):
        self._channels = channels
        self._samples = samples
    def get_channels(self): return self._channels
    def get_sample_count(self): return len(self._samples)
    def stream_samples(self, cancel_event=None):
        # The exporter passes a threading.Event; stop early once it is set.
        for row in self._samples:
            if cancel_event is not None and cancel_event.is_set():
                return
            yield row

values = [0.0, 0.5, 1.0]  # your samples, in volts
source = InMemorySource(
    channels=[ChannelDescriptor("NQ1", "9090...", "AI0", "Analog")],
    samples=[SampleRow(timestamp_ticks=t, channel_key="NQ1:9090...:AI0", value=v)
             for t, v in enumerate(values)],
)

with open("export.csv", "w") as f:
    CsvExporter().export(
        source, f,
        CsvExportOptions(use_relative_time=True, average_window=100),
    )
```

Relative time defaults to 3 decimals (1 ms); set
`CsvExportOptions(relative_time_decimals=...)` up to 7 for streams faster
than 1 kHz.

## SD Card Operations

These operations are on `DaqifiStreamingDevice`, which
`DaqifiDeviceFactory` connects (the `NyquistDevice` above has a smaller,
older set: `sd_list_files()`, `sd_get_file()`, `sd_delete_file()`).

```python
from daqifi.devices import DaqifiDeviceFactory
from daqifi.exceptions import (
    SdCardNotPresentException, SdCardFilesystemException,
    SdCardListIncompleteException, SdCardOperationException,
)

device = DaqifiDeviceFactory.connect_serial("/dev/ttyACM0")  # a COM port on Windows
try:
    files = device.get_sd_card_files()
    for f in files:
        print(f.path, f.size)
except RuntimeError as e:
    print(f"Not possible right now: {e}")  # e.g. SD logging in progress
except SdCardNotPresentException:
    print("No SD card inserted")
except SdCardFilesystemException as e:
    print(f"Filesystem error: {e}")
except SdCardListIncompleteException as e:
    print(f"Listing incomplete, try again: {e}")
except SdCardOperationException as e:
    print(f"Generic SD failure: {e}")
finally:
    device.disconnect()
```

`f.path` is the file with its folders, as the device lists it. Once the SD
directory has 64 entries, firmware v3.8.0 and newer records into folders `P001`,
`P002`, ... in it, e.g. `DAQiFi/P001/log.csv`. To download such a file, pass
`f.path` to `download_sd_card_file()`. It has to be exactly a path from the last
listing on this connection, and the device must have reported firmware v3.8.0 or
later on it (`initialize()` asks for the version). Any other name with a folder
raises `ValueError`, and so does a path with characters outside ASCII or a
leading space. Firmware v3.8.0 to v3.9.1 can't return a file whose name is
longer than 40 characters, `P001/` included; the download then raises
`TimeoutError`.

A bare `f.file_name` is sent as it is, and the device looks for it directly in
the SD directory. Files in subfolders can't be deleted through this library yet.
After setting another SD directory with a raw command, list the files again
before downloading by path.

Listing, downloading and deleting refuse while this session is logging to
the SD card; stop logging first. `is_logging_to_sd_card` and
`get_sd_logging_state()` report only recordings started through this
device object. The firmware has no query for it, so a recording started by
another client, another session or an earlier process reads `False`.

## Error Queue Inspection

The device maintains a SCPI error queue. `drain_errors` empties
it and returns the popped errors so callers can log, raise, or
discard them — much more useful than the legacy "fire and forget"
`clear_errors` for diagnosing silent failures (`-101` invalid
character, `-200` execution error, etc.).

```python
errors = device.drain_errors()        # returns list[str]
if errors:
    print("Pre-existing errors before our session:")
    for e in errors:
        print(f"  {e}")
# Subsequent commands now run against a known-clean error queue.
```

## Multi-NIC WiFi Discovery

On hosts with multiple network interfaces (Ethernet + WiFi, VPN
adapters, virtual NICs), the lower-level `WiFiDeviceFinder`
enumerates real NICs and binds the UDP discovery socket
per-interface so devices reachable via any LAN-attached NIC are
found — not just those on the default route. Virtual adapters
(loopback, Tailscale tunnels, etc.) are skipped automatically.

```python
from daqifi.device_finders import WiFiDeviceFinder
from datetime import timedelta

finder = WiFiDeviceFinder()
infos = finder.discover(timeout=timedelta(seconds=5))

for info in infos:
    print(f"{info.serial_number}  IP={info.ip_address}")
```

`DeviceInfo.local_interface_address` is the IP of the NIC that found the
board, and connecting from that `DeviceInfo` binds the TCP socket to it. That
sets the connection's source address, not its outgoing NIC: on Linux the
routing table still picks the route, so with two NICs on one subnet the
lower-metric one carries the traffic. A strict NIC needs policy routing or
`SO_BINDTODEVICE`, which this library doesn't do.

## Sending while another operation holds the device

`send()` serialises against text exchanges, so a command issued from one
thread waits while another flow holds the device. That wait is bounded by
`send_exchange_wait_s`, **60 seconds by default**, after which it raises
`ExchangeTimeoutError` and the command is **not** sent.

⚠ Some legitimate operations hold the device for much longer than that — an SD
card download can take up to 30 minutes, and a format is comparable. A send
issued from another thread during one of those will fail after 60 s unless you
raise the setting:

```python
device = DaqifiStreamingDevice(name="nq", transport=transport,
                               send_exchange_wait_s=45 * 60)
# or, per instance, at any time:
device.send_exchange_wait_s = 45 * 60
```

A send from a message-received callback never waits at all: if another flow
holds the device it is refused immediately, because that flow may be waiting
for the callback's own thread. The refusal is raised and logged with the
command name — on a callback path the log is what reaches you, since the
dispatch loop isolates handler exceptions.

## API Reference

### Main Classes

High-level convenience layer:

- **`NyquistDevice`**: Main device controller
- **`DeviceFinder`**: Device discovery (USB CDC + multi-NIC WiFi UDP)
- **`AnalogOutputChannel`**: Single DAC channel
- **`AnalogInputChannel`**: Single ADC channel
- **`DigitalIOChannel`**: Single DIO channel

Lower-level building blocks ported from `Daqifi.Core`
(use these when the high-level API doesn't fit):

- **`DaqifiDevice` / `DaqifiStreamingDevice`** (`daqifi.devices`) — direct port of the C# device classes
- **`DaqifiDeviceFactory`** (`daqifi.devices`) — `connect_serial(port)`, `connect_tcp(host, port)`, `connect_from_device_info(info)`
- **`SerialStreamTransport` / `TcpStreamTransport`** (`daqifi.transport`)
- **`SerialDeviceFinder` / `WiFiDeviceFinder`** (`daqifi.device_finders`)

Firmware update + export modules:

- **`DefaultFirmwareUpdateService`** (`daqifi.firmware`) — PIC32 + WIFI flash
- **`FirmwareUpdateServiceOptions`** (`daqifi.firmware.update_options`) — timeouts, retry counts, readiness probe
- **`CsvExporter` / `CsvExportOptions`** (`daqifi.export`) — sample → CSV writer
- **`ChannelDescriptor` / `SampleRow` / `SampleSource`** (`daqifi.export`) — exporter data model

### Enums

- **`BoardVariant`**: Device variants (NQ1, NQ2, NQ3)
- **`PowerState`**: Power states (STANDBY, POWERED_UP, POWERED_UP_EXT_DOWN)
- **`FirmwareUpdateState`** (`daqifi.enums`): firmware update lifecycle states

### Exceptions

Base + general:

- **`DAQiFiError`**: Base exception
- **`ConnectionError`**: Connection failed
- **`DeviceNotFoundError`**: No device found
- **`CommandError`**: SCPI command failed (carries the SCPI error code + raw response when available)
- **`ConfigurationError`**: Invalid configuration parameter
- **`FeatureNotSupportedError`**: Feature not available on this device variant
- **`PowerStateError`**: Device not in the required power state for the operation
- **`DeviceUnresponsiveError`**: the transport is up but the device never reported its channels to `initialize()` (over TCP, typically the SCPI listener wedged after cumulative connect/disconnect cycles); also a `TimeoutError`
- **`DeviceNotConnectedError`**: the operation needs a connected device (a `RuntimeError`); `is_shutting_down` when a disconnect on another thread cut a send off
- **`SerialPortConnectError`**: a serial port wouldn't open; `reason` says whether it was not found, in use or access denied (also a `serial.SerialException`)

SD card operations (port of upstream PR #182):

- **`SdCardOperationException`**: Base for SD card failures; carries the raw response lines
- **`SdCardBusyException`**: SD logging is in progress; stop it before the operation
- **`SdCardNotPresentException`**: No card inserted
- **`SdCardFilesystemException`**: Filesystem-level failure (corrupt, unreadable, etc.)
- **`SdCardTransferErrorException`**: the device hit a read error part-way through a download (`__TRANSFER_ERROR__`); the `bytes_received` bytes written are real content, but the file is incomplete
- **`SdCardDeleteOutcomeUnknownException`**: a delete was sent but its outcome couldn't be confirmed (no complete reply, or a transport error after it was sent); the file may be gone, so list the card to check

Every SD operation (list, download, delete, format) stops any running stream, leaves the device Ready and logs a warning that it did. The stream isn't resumed: call `start_streaming()` again when you're ready.

## Architecture

The API has two layers:

**High-level convenience layer** — what most callers use:

```
daqifi/
  ├── device.py           - NyquistDevice
  ├── discovery.py        - DeviceFinder
  ├── channels.py         - Channel classes
  └── exceptions.py       - Exception hierarchy
```

**Lower-level building blocks** ported 1:1 from C# `Daqifi.Core`
(use these when the high-level API doesn't fit your case):

```
daqifi/
  ├── devices.py          - DaqifiDevice, DaqifiStreamingDevice, DaqifiDeviceFactory
  ├── transport.py        - SerialStreamTransport, TcpStreamTransport
  ├── device_finders.py   - SerialDeviceFinder, WiFiDeviceFinder
  ├── communication.py    - ProtobufMessageParser, StreamMessageConsumer
  ├── streaming.py        - StreamManager, AsyncStreamManager, Sample
  ├── network.py          - NetworkConfiguration (WiFi/LAN settings)
  ├── sdcard.py           - SD card file operations
  ├── export.py           - CsvExporter + SampleSource
  ├── firmware/           - DefaultFirmwareUpdateService + bootloader, hex parser, etc.
  └── _internal/
        ├── comm.py       - SerialInterface (low-level SCPI I/O)
        └── scpi_commands.py - SCPI command factories (mirrors C# ScpiMessageProducer)
```

The package tree above is the module index.

## Alignment with daqifi-core

This Python API mirrors the C# daqifi-core library. Selected
correspondences:

| C# (daqifi-core) | Python (daqifi-python-core) |
|---|---|
| `NyquistDevice` | `NyquistDevice` |
| `DeviceFinder` | `DeviceFinder` |
| `DaqifiDevice` / `DaqifiStreamingDevice` | `DaqifiDevice` / `DaqifiStreamingDevice` (`daqifi.devices`) |
| `DaqifiDeviceFactory` | `DaqifiDeviceFactory` (`daqifi.devices`) |
| `AnalogOutputChannel` / `AnalogInputChannel` / `DigitalIOChannel` | same names (`daqifi.channels`) |
| `SerialStreamTransport` / `TcpStreamTransport` | same names (`daqifi.transport`) |
| `SerialDeviceFinder` / `WiFiDeviceFinder` | same names (`daqifi.device_finders`) |
| `ProtobufMessageParser` | `ProtobufMessageParser` (`daqifi.communication`) |
| `ScpiMessageProducer.*Async` | `scpi_commands.*` factories (`daqifi._internal.scpi_commands`) |
| `IFirmwareUpdateService` / `FirmwareUpdateService` | `FirmwareUpdateService` Protocol / `DefaultFirmwareUpdateService` (`daqifi.firmware`) |
| `CsvExporter` / `ChannelDescriptor` / `SampleRow` / `ISampleSource` | same names (`daqifi.export`) |
| `SdCardOperationException` (+ subclasses) | same names (`daqifi.exceptions`) |

## Known Issues

### Firmware Bug: Streaming Without Enabled Channels
Starting streaming without any enabled ADC channels causes a firmware crash (TLB exception). The Python API checks for enabled channels before starting streaming and raises a `ConfigurationError` if no channels are enabled.

**GitHub Issue:** [#132](https://github.com/daqifi/daqifi-nyquist-firmware/issues/132)

**Workaround:** Always enable at least one ADC channel before streaming:
```python
device.analog_inputs[0].enabled = True
stream = device.create_stream(channels=[0], sample_rate=10)
stream.start()
```

### WiFi TCP Connection Timing
When testing multiple streaming formats over WiFi TCP, allow 1 second between tests for the device to clean up connections.

## Troubleshooting

### Device Not Found
```
ConnectionError: Failed to connect to device
```
**Solutions:**
- Check device is connected: `ls -la /dev/ttyACM*`
- Verify correct port in code
- Check USB cable and device power
- On WSL: Use `usbipd` to attach device to WSL

### Permission Denied
```
PermissionError: [Errno 13] Permission denied: '/dev/ttyACM0'
```
**Solutions:**
- Add user to dialout group: `sudo usermod -a -G dialout $USER`
- Log out and back in for group changes to take effect
- Or run with sudo (not recommended)

### WiFi Connection Failed
```
No IP address - WiFi connection failed
```
**Solutions:**
- Verify SSID and password are correct
- Check WiFi network is in range
- Ensure security mode matches (0=Open, 3=WPA)
- Device must be POWERED_UP for WiFi to work
- Try increasing connection timeout in test config

### Streaming Timeout
```
Timeout waiting for samples
```
**Solutions:**
- Ensure at least one ADC channel is enabled
- Check device power state is POWERED_UP
- Verify sample rate is valid for device
- Check serial port connection is stable
