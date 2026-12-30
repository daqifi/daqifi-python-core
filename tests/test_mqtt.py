"""daqifi-mqtt against the simulated board, with a broker that only writes down what it gets."""

import json
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from daqifi import mqtt
from daqifi.mqtt import EXAMPLE, BoardNotReady, Bridge, SettingsError, read_settings

ROOT = Path(__file__).parent.parent
BASE = "daqifi/greenhouse"

SETTINGS = """
[mqtt]
host = localhost
[board]
id = greenhouse
name = Greenhouse
port = {port}
every = 2
[AI0]
name = Air temperature
unit = °C
scale = 10
offset = -5
[AI2]
[DIO3]
name = Door
class = door
[DIO4]
inverted = yes
[DIO5]
name = Fan
output = yes
"""


class Broker:
    """Stands in for the client of paho."""

    def __init__(self):
        self.sent = []
        self.topics = set()
        self.will = None

    def will_set(self, topic, payload, qos, retain):
        self.will = topic, payload, retain

    def subscribe(self, topic, qos=0):
        self.topics.add(topic)

    def publish(self, topic, payload, qos=0, retain=False):
        self.sent.append((topic, payload, retain))

    def connect(self):
        self.on_connect(self, None, None, 0)

    def deliver(self, topic, payload, retain=False):
        self.on_message(self, None, SimpleNamespace(topic=topic, payload=payload, retain=retain))

    def values(self, topic):
        return [payload for t, payload, _ in list(self.sent) if t == f"{BASE}/{topic}"]


def wait_for(condition, seconds=15):
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end, "it did not happen in time"
        time.sleep(0.02)


class FakeBoard:
    model, firmware, serial_number = "Nq1", "3.10.0", "1234567890123456"

    def __init__(self, settings=None, serial_number=None):
        self.problem = None
        self.switched = []
        self.is_closed = False

    def check(self):
        if self.problem:
            raise self.problem

    def read_analog(self):
        return {"ai0": 21.123456789, "ai2": 1.0}

    def read_digital(self):
        return {"dio3": False}

    def switch(self, channel, on):
        self.switched.append((channel.key, on))

    def close(self):
        self.is_closed = True


@pytest.fixture
def start():
    running = []

    def start_bridge(text, open_board):
        broker = Broker()
        bridge = Bridge(read_settings(text, {}), broker, open_board)
        thread = threading.Thread(target=bridge.run, args=(broker.connect,), daemon=True)
        thread.start()
        running.append((bridge, thread))
        return bridge, broker

    yield start_bridge
    for bridge, thread in running:
        bridge.stop()
        thread.join(10)
        assert not thread.is_alive()


def test_the_example_is_a_settings_file():
    settings = read_settings(EXAMPLE, {"DAQIFI_MQTT_PASSWORD": "from the environment"})

    assert [c.key for c in settings.channels] == ["ai0", "ai1", "dio3"]
    assert settings.channels[0].device_class == "temperature"
    assert settings.password == "from the environment"
    assert "from the environment" not in repr(settings)


@pytest.mark.parametrize("text, says", [
    ("[AI0]", "[mqtt] needs a host"),
    ("[mqtt]\nhost = h", "no input"),
    ("[mqtt]\nhost = h\n[AI16]", "[AI16] is not an input"),
    ("[mqtt]\nhost = h\n[AI0]\nscal = 2", "scal"),
    ("[mqtt]\nhost = h\n[AI0]\nscale = 2,5", "scale = 2,5 must be a number"),
    ("[mqtt]\nhost = h\n[AI0]\n[ai0]", "two sections"),
    ("[mqtt]\nhost = h\n[DIO1]\noutput = maybe", "output = maybe must be yes or no"),
    ("[mqtt]\nhost = h\n[DIO1]\noutput = yes\ninverted = yes", "inverted"),
    ("[mqtt]\nhost = h\nport = 99999\n[AI0]", "port must be a whole number"),
    ("[mqtt]\nhost = h\n[board]\nevery = 0\n[AI0]", "at least 2"),
    ("[mqtt]\nhost = h\n[board]\nid = a/b\n[AI0]", "id can have"),
    ("host = h", "no section headers"),
])
def test_a_wrong_setting_is_named(text, says):
    with pytest.raises(SettingsError) as problem:
        read_settings(text, {})
    assert says in str(problem.value)


def test_from_the_board_to_the_broker_and_back(start, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "examples"))
    from simulated_board import SimulatedBoard

    # AI0 is 0.5 V and AI2 is 1.5 V, both with the hum of the mains.
    import math
    monkeypatch.setattr(SimulatedBoard, "volts", lambda board, channel, seconds: (
        0.5 + channel / 2 + 0.4 * math.sin(2 * math.pi * 60 * seconds)))
    with SimulatedBoard() as board:
        bridge, broker = start(SETTINGS.format(port=board.port), mqtt.Board)
        wait_for(lambda: len(broker.values("ai0")) >= 2)

        assert broker.will == (f"{BASE}/status", "offline", True)
        assert broker.values("status")[-1] == "online"
        assert float(broker.values("ai0")[-1]) == pytest.approx(0.5 * 10 - 5, abs=0.1)
        assert float(broker.values("ai2")[-1]) == pytest.approx(1.5, abs=0.01)
        assert broker.values("dio3")[-1] == "OFF"
        assert broker.values("dio4")[-1] == "ON"  # inverted
        assert broker.values("dio5")[-1] == "OFF"

        board.inputs = 1 << 3
        wait_for(lambda: broker.values("dio3")[-1] == "ON", 1.5)
        broker.deliver(f"{BASE}/dio5/set", b"ON")
        wait_for(lambda: broker.values("dio5")[-1] == "ON", 1.5)

        bridge.stop()
        wait_for(lambda: broker.values("status")[-1] == "offline")


def test_a_board_that_records_is_left_alone(monkeypatch):
    stopped = []

    class Connection:
        session_active = True

        def __enter__(self):
            return self

        def __exit__(self, *_):
            stopped.append("closed")

    connection = Connection()
    monkeypatch.setattr(mqtt.NyquistDevice, "connect", lambda port: connection)
    monkeypatch.setattr(
        mqtt.DaqifiDeviceFactory, "_connect_with_transport", lambda *_: pytest.fail("this stops the recording"))

    with pytest.raises(BoardNotReady, match="recording"):
        mqtt.Board(read_settings(SETTINGS.format(port="x"), {}))
    assert stopped == ["closed"]


@pytest.fixture
def simulated(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "examples"))
    from simulated_board import SimulatedBoard

    with SimulatedBoard() as board:
        yield board


def leave_a_stream(port, rate):
    """What a program leaves behind that was killed, or whose cable was pulled."""
    import serial

    with serial.Serial(port, 115200) as link:
        link.write(b"ENABLE:VOLTAGE:DC 5\r\nDIO:PORT:ENABLE 1\r\nSYSTEM:STREAM:START %d\r\n" % rate)
        time.sleep(0.3)


TAKE_OVER = SETTINGS.replace("[AI0]", "take_over = yes\n[AI0]", 1)


def test_with_take_over_its_own_old_stream_does_not_keep_it_out(start, simulated):
    leave_a_stream(simulated.port, mqtt.SAMPLE_RATE)

    bridge, broker = start(TAKE_OVER.format(port=simulated.port), mqtt.Board)

    wait_for(lambda: broker.values("ai0"), 25)
    assert broker.values("status")[-1] == "online"


@pytest.mark.parametrize("text, rate, interface", [
    (SETTINGS, mqtt.SAMPLE_RATE, 0),  # it can be its own, or that of another program
    (TAKE_OVER, 100, 0),  # another program
    (TAKE_OVER, mqtt.SAMPLE_RATE, 3),  # a recording on the SD card, with a stream beside it
])
def test_the_stream_of_someone_else_goes_on(simulated, text, rate, interface):
    leave_a_stream(simulated.port, rate)
    simulated.interface = interface

    with pytest.raises(BoardNotReady, match="another program"):
        mqtt.Board(read_settings(text.format(port=simulated.port), {}))
    assert simulated.is_streaming


@pytest.mark.parametrize("board_id", ["id = greenhouse", ""])
@pytest.mark.parametrize("streams", [False, True])
def test_another_board_in_its_place_is_left_alone(start, simulated, monkeypatch, caplog, board_id, streams):
    from simulated_board import SimulatedBoard

    monkeypatch.setattr(mqtt, "RETRY_EVERY", 0.2)
    ports = [simulated.port]
    monkeypatch.setattr(mqtt.Board, "_find", staticmethod(lambda: ports[0]))
    opened = []

    def open_board(*args):
        opened.append(mqtt.Board(*args))
        return opened[-1]

    base = f"daqifi/{'greenhouse' if board_id else simulated._serial}"
    text = TAKE_OVER.replace("id = greenhouse", board_id).format(port="auto")
    with SimulatedBoard(serial=0xABCDEF) as other:
        bridge, broker = start(text, open_board)
        wait_for(lambda: f"{base}/ai0" in [t for t, _, _ in broker.sent])
        if streams:
            leave_a_stream(other.port, mqtt.SAMPLE_RATE)
        ports[0] = other.port

        def gone():
            raise BoardNotReady("The board sends nothing any more.")

        opened[0].check = gone
        wait_for(lambda: "not the board" in caplog.text, 60)
        sent = len(broker.sent)
        broker.deliver(f"{base}/dio5/set", b"ON")
        time.sleep(1)

        assert len(opened) == 1
        assert (other._directions, other._outputs) == (0, 0)
        assert other.is_streaming == streams
        assert broker.sent[sent - 1:] == [(f"{base}/status", "offline", True)]

        # The first board comes back, and it goes on.
        ports[0] = simulated.port
        wait_for(lambda: broker.sent[-1][0] != f"{base}/status" and len(opened) == 2, 60)


def test_a_board_that_takes_the_port_after_the_check_is_left_alone(simulated, monkeypatch):
    """The name of the port leads to another board from the second time on that it is opened."""
    import serial
    from simulated_board import SimulatedBoard

    opened = []
    real = serial.Serial

    def open_port(*args, **options):
        opened.append(options["port"])
        if len(opened) > 1:
            options["port"] = other.port
        return real(*args, **options)

    with SimulatedBoard(serial=0xABCDEF) as other:
        leave_a_stream(other.port, mqtt.SAMPLE_RATE)
        other.interface = 3  # it records to its SD card too
        monkeypatch.setattr(serial, "Serial", open_port)

        board = mqtt.Board(read_settings(SETTINGS.format(port=simulated.port), {}))
        try:
            wait_for(board.read_analog)
        finally:
            board.close()

        assert board.serial_number == str(simulated._serial)
        assert other.is_streaming
        assert opened == [simulated.port]
        wait_for(lambda: not simulated.is_streaming)


def test_a_stream_that_hides_the_identity_is_also_someone_elses(monkeypatch):
    """What a board did at 500 and 1,000 Hz: the identity got lost between the samples."""
    from daqifi.exceptions import ConnectionError as DAQiFiConnectionError

    error = DAQiFiConnectionError("Failed to initialize device: no *IDN? identity line")
    error.session_stream_pouring = True

    def connect(port, **options):
        assert not options, "this can stop the stream"
        raise error

    monkeypatch.setattr(mqtt.NyquistDevice, "connect", connect)
    settings = read_settings(SETTINGS.format(port="x"), {})
    with pytest.raises(BoardNotReady, match="another program"):
        mqtt.Board(settings)

    # Without a stream it is another fault, and its own message stays.
    error.session_stream_pouring = False
    with pytest.raises(DAQiFiConnectionError, match="identity"):
        mqtt.Board(settings)


def test_home_assistant_learns_what_there_is_and_what_left(start):
    bridge, broker = start(SETTINGS.format(port="x"), FakeBoard)
    wait_for(lambda: any(t.endswith("/config") for t, _, _ in broker.sent))
    topic, payload, retained = next(m for m in broker.sent if m[0].endswith("/config"))
    message = json.loads(payload)
    components = message["components"]

    assert (topic, retained) == ("homeassistant/device/daqifi_greenhouse/config", False)
    assert components["ai0"] == {
        "platform": "sensor", "name": "Air temperature", "state_topic": f"{BASE}/ai0",
        "unit_of_measurement": "°C", "state_class": "measurement", "device_class": "temperature",
        "suggested_display_precision": 2, "expire_after": 11, "unique_id": "daqifi_greenhouse_ai0",
    }
    assert components["ai2"]["suggested_display_precision"] == 3
    assert components["dio3"]["device_class"] == "door"
    assert components["dio5_switch"]["command_topic"] == f"{BASE}/dio5/set"
    # A platform and nothing else removes what an older settings file made.
    assert components["ai1"] == {"platform": "sensor"}
    assert components["dio5"] == {"platform": "binary_sensor"}
    assert FakeBoard.serial_number not in payload

    # Home Assistant started again and has forgotten the board.
    broker.sent.clear()
    broker.deliver("homeassistant/status", b"online")
    wait_for(lambda: broker.values("ai0") and any(t == topic for t, _, _ in broker.sent), 2)


def test_only_a_new_command_switches_an_output(start, caplog):
    boards = []
    bridge, broker = start(SETTINGS.format(port="x"), lambda *_: boards.append(FakeBoard()) or boards[-1])
    wait_for(lambda: f"{BASE}/dio5/set" in broker.topics)

    broker.deliver(f"{BASE}/status", b"offline", retain=True)  # its own, and no command
    assert not caplog.records
    broker.deliver(f"{BASE}/dio5/set", b"ON", retain=True)
    assert "stored command" in caplog.text
    broker.deliver(f"{BASE}/dio5/set", b"on")
    broker.deliver(f"{BASE}/dio3/set", b"ON")  # an input
    broker.deliver(f"{BASE}/dio5/set", b"ON")
    broker.deliver(f"{BASE}/dio5/set", b"OFF")

    wait_for(lambda: len(boards[0].switched) >= 2)
    assert boards[0].switched == [("dio5", True), ("dio5", False)]


def test_a_board_that_is_gone_is_unavailable_and_comes_back(start, monkeypatch, caplog):
    monkeypatch.setattr(mqtt, "RETRY_EVERY", 0.05)
    boards = []

    def open_board(settings, serial_number):
        if len(boards) == 1 and len(caplog.records) < 1:
            raise BoardNotReady("No board found.")
        boards.append(FakeBoard())
        return boards[-1]

    bridge, broker = start(SETTINGS.format(port="x"), open_board)
    wait_for(lambda: broker.values("ai0"))
    boards[0].problem = BoardNotReady("The board sends nothing any more.")

    wait_for(lambda: "offline" in broker.values("status"))
    assert boards[0].is_closed
    # A command from while it was away is too old when it comes back.
    broker.deliver(f"{BASE}/dio5/set", b"ON")
    wait_for(lambda: broker.values("status")[-1] == "online")
    time.sleep(0.4)
    assert boards[-1].switched == []


def test_silence_means_that_the_board_is_gone(monkeypatch):
    board = mqtt.Board.__new__(mqtt.Board)
    board._last_sample = time.monotonic()
    board.check()
    board._last_sample -= mqtt.SILENCE + 1
    with pytest.raises(BoardNotReady, match="sends nothing"):
        board.check()


@pytest.mark.parametrize("mask, values, expected", [
    (0, [1.0, 2.0], {"ai0": 1.0, "ai2": 2.0}),
    (2, [2.0], {"ai2": 2.0}),
    (0, [2.0], {}),  # Whose value this is can't be told.
])
def test_a_short_frame_gives_no_value_to_the_wrong_input(mask, values, expected):
    from daqifi._internal.proto.DaqifiOutMessage_pb2 import DaqifiOutMessage

    settings = read_settings("[mqtt]\nhost = h\n[AI0]\n[AI2]", {})
    board = mqtt.Board.__new__(mqtt.Board)
    board._analog, board._lock, board._sums, board._lines = list(settings.channels), threading.Lock(), {}, None
    board._on_frame(DaqifiOutMessage(analog_in_data_float=values, analog_in_data_mask=mask))
    assert board.read_analog() == expected


def test_the_program_says_what_is_missing(tmp_path, capsys, monkeypatch):
    assert mqtt.main(["--example"]) == 0
    assert "[AI0]" in capsys.readouterr().out

    file = tmp_path / "daqifi.ini"
    file.write_text("[AI0]\n", encoding="utf-8")
    assert mqtt.main([str(file)]) == 2
    assert "needs a host" in capsys.readouterr().err

    file.write_text(EXAMPLE, encoding="utf-8")
    monkeypatch.setitem(sys.modules, "paho", None)
    monkeypatch.setitem(sys.modules, "paho.mqtt", None)
    monkeypatch.setitem(sys.modules, "paho.mqtt.client", None)
    assert mqtt.main([str(file)]) == 2
    assert 'pip install "daqifi[mqtt]"' in capsys.readouterr().err


def test_the_flow_for_node_red_reads_and_writes_the_topics_of_the_bridge():
    nodes = json.loads((ROOT / "examples" / "node-red-flow.json").read_text(encoding="utf-8"))
    ids = {n["id"] for n in nodes}

    assert {n["topic"] for n in nodes if n["type"] == "mqtt in"} == {"daqifi/+/+", "daqifi/+/ai0"}
    assert all(target in ids for n in nodes for wire in n.get("wires", []) for target in wire)
