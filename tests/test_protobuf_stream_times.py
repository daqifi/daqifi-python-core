"""A ProtoBuf stream has the sample times of the device, as JSON and CSV have."""

import os
from pathlib import Path

import pytest

from daqifi import NyquistDevice

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Windows has no virtual serial ports")


@pytest.fixture
def board(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parent.parent / "examples"))
    from simulated_board import SimulatedBoard

    with SimulatedBoard() as simulated:
        yield simulated


def test_samples_are_one_period_apart_and_say_that_they_are_raw(board):
    with NyquistDevice.connect(board.port) as device:
        device.analog_inputs[0].enabled = True
        with device.create_stream(channels=[0], sample_rate=100, format=0) as stream:
            samples = stream.read(num_samples=50, timeout=10)

    times = [sample.timestamp for sample in samples]
    assert len(times) == 50
    assert [b - a for a, b in zip(times, times[1:])] == pytest.approx([0.01] * 49, abs=1e-6)
    assert {sample.units for sample in samples} == {"raw"}
    # The values belong to these times: the board sends this sine wave.
    for sample in samples:
        volts = sample[0] / 4096 * 5.0
        assert volts == pytest.approx(board.volts(0, sample.timestamp), abs=0.01)
