![DAQiFi Python: read and drive a DAQiFi Nyquist from Python](https://raw.githubusercontent.com/daqifi/daqifi-python-core/main/.github/images/readme-banner.webp)

# DAQiFi Python

[![PyPI](https://img.shields.io/pypi/v/daqifi?style=flat-square&color=0083B7)](https://pypi.org/project/daqifi/)
[![Python](https://img.shields.io/pypi/pyversions/daqifi?style=flat-square&color=0083B7)](https://pypi.org/project/daqifi/)
[![License: MIT](https://img.shields.io/badge/license-MIT-0083B7?style=flat-square)](https://github.com/daqifi/daqifi-python-core/blob/main/LICENSE)

**[Install](#install)** · **[Quick start](#quick-start)** · **[Guide](https://github.com/daqifi/daqifi-python-core/blob/main/docs/guide.md)** · **[Notebooks](#notebooks)** · **[Home Assistant](#home-assistant-and-node-red)** · **[Report a problem](https://github.com/daqifi/daqifi-python-core/issues)** · **[daqifi.com](https://daqifi.com/)**

The Python library for [DAQiFi Nyquist](https://daqifi.com/) data acquisition devices. Find a device, read its inputs,
stream them to your code or a CSV file, and drive its outputs, over USB or WiFi.

## Install

```bash
pip install daqifi
```

You need Python 3.9 or newer.

## Quick start

```python
from daqifi import BoardVariant, DeviceFinder, NyquistDevice

# Discover devices
devices = DeviceFinder.discover()
print(f"Found {len(devices)} device(s)")

# Connect to first device
device = NyquistDevice.connect(devices[0])

# Power up
device.power_up()

# Control DAC (NQ3 only; raises FeatureNotSupportedError on NQ1/NQ2)
if device.variant == BoardVariant.NQ3:
    device.analog_outputs[0].voltage = 5.0

# Configure ADC (the input range is fixed on NQ1/NQ2, configurable on NQ3)
if device.variant == BoardVariant.NQ3:
    device.analog_inputs[0].range = "10V"
device.analog_inputs[0].enabled = True

# Control DIO
device.digital_io[0].direction = "output"
device.digital_io[0].state = True

# Disconnect
device.disconnect()
```

`DeviceFinder` looks on USB and on the network. If you know the port, pass it to `connect()`, for example `"COM3"` or
`"/dev/ttyACM0"`.

## What you can do

| | |
| --- | --- |
| **[Find devices](https://github.com/daqifi/daqifi-python-core/blob/main/docs/guide.md#device-discovery)** | On USB, and on every network interface of the computer |
| **[Stream](https://github.com/daqifi/daqifi-python-core/blob/main/docs/guide.md#data-streaming)** | JSON, CSV or Protocol Buffers, with a loop, a callback or `async` |
| **[Read analog inputs](https://github.com/daqifi/daqifi-python-core/blob/main/docs/guide.md#adc-configuration)** | Values in volts |
| **[Use digital terminals](https://github.com/daqifi/daqifi-python-core/blob/main/docs/guide.md#digital-io)** | 16 inputs or outputs |
| **[Drive analog outputs](https://github.com/daqifi/daqifi-python-core/blob/main/docs/guide.md#dac-control-nq3-only)** | On a Nyquist 3 |
| **[Export CSV](https://github.com/daqifi/daqifi-python-core/blob/main/docs/guide.md#csv-export)** | Absolute or relative times, and averages if you want them |
| **[Work with the SD card](https://github.com/daqifi/daqifi-python-core/blob/main/docs/guide.md#sd-card-operations)** | List, download and delete recordings |
| **[Find errors](https://github.com/daqifi/daqifi-python-core/blob/main/docs/guide.md#error-queue-inspection)** | Read the error queue of the device |
| **[Update firmware](https://github.com/daqifi/daqifi-python-core/blob/main/docs/firmware-update.md)** | With a check of what was written |

## Notebooks

Three [Jupyter notebooks](https://github.com/daqifi/daqifi-python-core/tree/main/examples/notebooks)
[read a voltage](https://github.com/daqifi/daqifi-python-core/blob/main/examples/notebooks/1-read.ipynb),
[record to a CSV file](https://github.com/daqifi/daqifi-python-core/blob/main/examples/notebooks/2-record.ipynb), and
[plot a signal and find its frequency](https://github.com/daqifi/daqifi-python-core/blob/main/examples/notebooks/3-plot.ipynb).

No device yet? On Linux and macOS, they also run with a simulated one. From a clone of this repository:

```bash
pip install -e . jupyterlab pandas matplotlib
python examples/simulated_board.py
```

It prints the name of its port. In a second terminal, give that name to Jupyter:

```bash
DAQIFI_PORT=/dev/pts/3 jupyter lab examples/notebooks
```

## Home Assistant and Node-RED

`daqifi-mqtt` sends the values of a Nyquist on USB to an MQTT broker. The inputs appear in Home Assistant by themselves,
with their names and units, and an output is a switch there. Node-RED and other MQTT programs read the same topics.
[The guide](https://github.com/daqifi/daqifi-python-core/blob/main/docs/mqtt.md) has the setup.

![The inputs of a Nyquist in Home Assistant, with names and units](https://raw.githubusercontent.com/daqifi/daqifi-python-core/main/docs/images/home-assistant.png)

## Devices

| Device | Analog inputs | Analog outputs | Digital terminals |
| --- | --- | --- | --- |
| **Nyquist 1** (`NQ1`) | 16, 12-bit | | 16 |
| **Nyquist 2** (`NQ2`) | 16, 24-bit | | 16 |
| **Nyquist 3** (`NQ3`) | 8, 18-bit | 8 | 16 |

## Work on it

```bash
git clone https://github.com/daqifi/daqifi-python-core.git
cd daqifi-python-core
pip install -e . pytest pytest-asyncio
python -m pytest tests --ignore=tests/integration/hardware
```

These tests need no device. [CONTRIBUTING.md](https://github.com/daqifi/daqifi-python-core/blob/main/CONTRIBUTING.md) has the rest, and [CHANGELOG.md](https://github.com/daqifi/daqifi-python-core/blob/main/CHANGELOG.md) says
what changed in each version.

## Support

[Open an issue](https://github.com/daqifi/daqifi-python-core/issues), or [contact DAQiFi](https://daqifi.com/contact).
To report a vulnerability, read [SECURITY.md](https://github.com/daqifi/daqifi-python-core/blob/main/SECURITY.md).

## The DAQiFi family

| Project | What it is |
| --- | --- |
| [DAQiFi App](https://github.com/daqifi/daqifi-app) | See, record and analyze live signals on Windows, macOS, Linux, Android and iOS |
| [DAQiFi Live](https://github.com/daqifi/daqifi-live) | The same signals in a web page, with nothing to install: [live.daqifi.com](https://live.daqifi.com/) |
| [DAQiFi Monitor](https://github.com/daqifi/daqifi-monitor) | Long recordings on the device, collected for you and readable from anywhere (beta) |
| [DAQiFi Core](https://github.com/daqifi/daqifi-core) | The .NET SDK, and an MCP server for AI assistants |
| **DAQiFi Python** (this repository) | The Python library, with notebooks, Home Assistant and Node-RED |
| [DAQiFi for LabVIEW](https://github.com/daqifi/daqifi-labview) | VIs for LabVIEW |
| [Nyquist Firmware](https://github.com/daqifi/daqifi-nyquist-firmware) | The firmware that runs on every Nyquist |
| [Nyquist Hardware](https://github.com/daqifi/daqifi-nyquist-hardware) | Open schematics |

---

Made by [DAQiFi](https://daqifi.com/) · [Contact](https://daqifi.com/contact) · [MIT license](https://github.com/daqifi/daqifi-python-core/blob/main/LICENSE)
