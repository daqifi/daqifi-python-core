"""The simulated board of the examples, when nobody reads what it sends."""

import json
import os
import threading
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Windows has no virtual serial ports")


@pytest.fixture
def full_board(monkeypatch):
    """A board whose stream has filled the port, because the program reads nothing."""
    monkeypatch.syspath_prepend(str(Path(__file__).parent.parent / "examples"))
    from simulated_board import SimulatedBoard

    board = SimulatedBoard()
    client = os.open(board.port, os.O_RDWR | os.O_NOCTTY)
    os.write(client, b"CONFIGURE:ADC:CHANNEL 0,1\nSYSTEM:STREAM:FORMAT 1\nSYSTEM:STREAM:START 1000\n")
    time.sleep(1)
    assert board._rate == 1000
    yield board, client
    os.close(client)
    if not board._stopping.is_set():
        board.close()


def test_it_closes_while_nobody_reads(full_board):
    board, _ = full_board

    closing = threading.Thread(target=board.close, daemon=True)
    closing.start()
    closing.join(3)

    assert not closing.is_alive()


def test_it_takes_commands_and_loses_no_byte_while_nobody_reads(full_board):
    board, client = full_board
    os.write(client, b"SYSTEM:STREAM:STOP\n*IDN?\n")
    data, end = b"", time.monotonic() + 10
    while b"DAQiFi,Nq1" not in data or not data.endswith(b"\r\n"):
        assert time.monotonic() < end, "no answer"
        data += os.read(client, 4096)

    _, *records, identity = data.decode().splitlines()
    times = [json.loads(record)["ts"] for record in records]
    assert len(times) > 10
    assert {b - a for a, b in zip(times, times[1:])} <= {49_999, 50_000, 50_001}  # 1 ms
    assert identity.startswith("DAQiFi,Nq1")
