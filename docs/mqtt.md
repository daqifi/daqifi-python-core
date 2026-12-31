# Home Assistant, Node-RED and MQTT

`daqifi-mqtt` reads a Nyquist on USB and sends its values to an MQTT broker. It runs
on the computer that the board is plugged into, for example a Raspberry Pi.

![The inputs of a board in Home Assistant](images/home-assistant.png)

## Start

1. You need an MQTT broker. In Home Assistant, install the Mosquitto broker app and
   then the MQTT integration.
2. Install the program and write a settings file:

   ```bash
   pip install "daqifi[mqtt] @ git+https://github.com/daqifi/daqifi-python-core"
   daqifi-mqtt --example > daqifi.ini
   ```

   This installs it from GitHub, because `daqifi` 0.3.0 on PyPI does not have
   `daqifi-mqtt` yet.

3. Change `daqifi.ini`: the address of the broker, its user name and password, and a
   section for each input that you use.
4. Run it:

   ```bash
   daqifi-mqtt daqifi.ini
   ```

The board is now under **Settings > Devices & services > MQTT**. When you change the
file, start the program again. An input that you took out of the file leaves Home
Assistant too.

## Settings

An analog value is `voltage × scale + offset`, in your unit. An LM35 gives 10 mV for
each degree, so its scale is 100. For two known points, the scale is the difference
of the values divided by the difference of the voltages.

| Section | Setting | What it does |
| --- | --- | --- |
| `[mqtt]` | `host`, `port`, `username`, `password`, `tls` | The broker. The password can also come from the environment variable `DAQIFI_MQTT_PASSWORD` |
| | `discovery_prefix` | Only when you changed it in Home Assistant. It is `homeassistant` |
| `[board]` | `name` | What Home Assistant calls the board |
| | `port` | `auto`, or a serial port when there is more than one board |
| | `id` | The board in the topics. Without it, that is the serial number |
| | `every` | Seconds between two analog values, 2 or more. It is 10 |
| | `take_over` | `yes` ends a stream that looks like an old one of this program, see below. It is `no` |
| `[AI0]` to `[AI15]` | `name`, `unit`, `scale`, `offset` | An analog input |
| | `class` | The [kind of value](https://www.home-assistant.io/integrations/sensor/#device-class), such as `humidity`. The usual units of voltage, current, power, temperature and pressure need none |
| `[DIO0]` to `[DIO15]` | `name` | A digital input |
| | `class` | The [kind of input](https://www.home-assistant.io/integrations/binary_sensor/#device-class), such as `door` |
| | `inverted` | `yes` when a low level means on |
| | `output` | `yes` makes it an output, which is a switch in Home Assistant |

When an analog input does not appear, its `class` and its unit probably do not fit
together. The log of Home Assistant says so.

## What it does

- An analog value is the mean of all samples since the one before, 110 a second. That
  takes the hum of the mains out.
- A digital input is looked at four times a second. A pulse shorter than that can be
  missed.
- When the cable is out or the program stops, the values become unavailable. The
  program looks for the board again every 5 seconds.
- A board that is recording to its SD card, or streaming for another program, is left alone until it is done.
- A board with a battery goes on with its stream after a replug, or when the program was
  killed. The program can't be sure that this stream is its own, so it leaves the board
  alone until you restart it. If no other program uses the board, set `take_over = yes`.
  Then the program ends a stream to USB alone at 105 to 115 samples a second, which is how
  its own looks, and goes on without you. A recording on the SD card is never ended.
- The program stays with the board that it found first. Another one in its place is left
  alone until you start the program again.
- Other programs can't use the board while this one runs.

**Outputs.** A line that was an input becomes an output at low. An output keeps its
level when the program stops or the broker is gone. So don't use one for something that
must switch off by itself, such as a heater. A command that the broker stored is
ignored, because it can be old.

## Topics

| Topic | Value |
| --- | --- |
| `daqifi/<id>/status` | `online` or `offline` (retained) |
| `daqifi/<id>/ai0` | A number, in your unit |
| `daqifi/<id>/dio3` | `ON` or `OFF`, at each change and with each analog value |
| `daqifi/<id>/dio5/set` | Send `ON` or `OFF` to switch an output |

Everyone who can write to the broker can switch the outputs. Give the broker a password.

## Node-RED

Import [examples/node-red-flow.json](../examples/node-red-flow.json) and set the address
of your broker in it. It shows all values, and it switches DIO5 on when AI0 is above 28,
and off below 27.

## Without a board

On Linux and macOS, `python examples/simulated_board.py` from a clone of this repository
prints a port for `port` in the settings file. Its values are made up.
