"""The notebooks run from start to end against the simulated board."""

import json
import math
import os
import random
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
NOTEBOOKS = sorted((ROOT / "examples" / "notebooks").glob("*.ipynb"))


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def code_of(path):
    """The code cells as one script. Commands of Jupyter are left out."""
    cells = ["".join(c["source"]) for c in load(path)["cells"] if c["cell_type"] == "code"]
    return "\n".join(c for c in cells if not c.startswith("%"))


@pytest.fixture
def run(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "examples"))
    from simulated_board import SimulatedBoard

    def run_notebook(name, check=""):
        with SimulatedBoard() as board:
            # A process of its own, as a notebook has. Its folder takes the files that it writes.
            done = subprocess.run(
                [sys.executable, "-c", code_of(ROOT / "examples" / "notebooks" / name) + "\n" + check],
                cwd=tmp_path, capture_output=True, text=True, timeout=120,
                env={**os.environ, "DAQIFI_PORT": board.port, "MPLBACKEND": "Agg", "PYTHONPATH": str(ROOT)},
            )
        assert done.returncode == 0, done.stderr
        assert "Nq1, firmware 3.10.0" in done.stdout
        return done.stdout

    return run_notebook


def test_there_are_three_notebooks_without_saved_output():
    assert len(NOTEBOOKS) == 3
    for path in NOTEBOOKS:
        for cell in load(path)["cells"]:
            assert not cell.get("outputs"), f"{path.name} has output of a run, which can hold a serial number"


def test_read(run):
    output = run("1-read.ipynb")

    volts = [float(v) for v in re.findall(r"^AI\d: ([\d.]+) V$", output, re.M)]
    assert len(volts) == 2
    assert all(0.5 <= v <= 4.5 for v in volts)
    assert "DIO1 is low" in output


def test_record(run, tmp_path):
    output = run("2-record.ipynb")

    assert "500 samples in 4.99 s" in output
    assert len((tmp_path / "recording.csv").read_text().splitlines()) == 501


def test_a_second_recording_leaves_the_first_one(run, tmp_path):
    (tmp_path / "recording.csv").write_text("an earlier recording")
    (tmp_path / "recording-2.csv").write_text("another one")

    output = run("2-record.ipynb")

    assert (tmp_path / "recording.csv").read_text() == "an earlier recording"
    assert (tmp_path / "recording-2.csv").read_text() == "another one"
    new = (tmp_path / "recording-3.csv").read_text().splitlines()
    assert len(new) == 501
    assert "Saved as recording-3.csv\n" + "\n".join(new[:4]) in output


def test_plot(run):
    output = run("3-plot.ipynb", check='print("found", *main.values())')

    # The simulated inputs 0 and 1 have a period of 1 s and 2 s.
    found = [float(v) for v in re.search(r"^found (.+)$", output, re.M).group(1).split()]
    assert all(math.isclose(a, b, abs_tol=1e-9) for a, b in zip(found, [1.0, 0.5]))
    assert len(found) == 2


def test_plot_of_noise_names_no_frequency(run, monkeypatch):
    from simulated_board import SimulatedBoard

    signal, noise = SimulatedBoard.volts, random.Random(1)
    monkeypatch.setattr(
        SimulatedBoard, "volts",
        lambda board, channel, seconds: noise.gauss(2.5, 0.01) if channel == 1 else signal(board, channel, seconds),
    )

    output = run("3-plot.ipynb")

    assert "channel_0: 1.0 Hz" in output
    assert "channel_1: only noise" in output
