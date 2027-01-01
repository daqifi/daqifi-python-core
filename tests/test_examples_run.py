"""The examples run on the port that the command line names."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

EXAMPLES = Path(__file__).parent.parent / "examples"

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Windows has no virtual serial ports")


@pytest.mark.parametrize("name", ["basic_adc.py", "streaming_context.py"])
def test_example_runs_on_the_simulated_board(monkeypatch, tmp_path, name):
    monkeypatch.syspath_prepend(str(EXAMPLES))
    from simulated_board import SimulatedBoard

    with SimulatedBoard() as board:
        run = subprocess.run([sys.executable, str(EXAMPLES / name), board.port],
                             cwd=tmp_path, capture_output=True, text=True, timeout=60)

    assert run.returncode == 0, run.stderr
    assert "Connected to NQ1" in run.stdout


def test_the_simulated_board_says_its_power_state(monkeypatch):
    monkeypatch.syspath_prepend(str(EXAMPLES))
    from simulated_board import SimulatedBoard

    from daqifi import NyquistDevice, PowerState

    with SimulatedBoard() as board, NyquistDevice.connect(board.port) as device:
        device.power_up()
        assert device.power_state == PowerState.POWERED_UP
