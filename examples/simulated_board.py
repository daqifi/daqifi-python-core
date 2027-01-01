#!/usr/bin/env python3
"""
A simulated Nyquist 1 on a virtual serial port, to try the examples without a board.

    python examples/simulated_board.py

It prints the name of its port. Give that name to an example, or to a notebook
through the DAQIFI_PORT environment variable. Linux and macOS only: Windows has
no virtual serial ports of its own.

It knows only the commands that the notebooks, the examples and daqifi-mqtt need. The values are made up: a
sine wave on each input, with another period on each. It says nothing about how a
real board behaves under load or after a fault.
"""

import argparse
import json
import math
import os
import re
import sys
import threading
import time

TICK_HZ = 50_000_000
INPUTS = 16
LINES = 16
RESOLUTION = 4096
RANGE = 5.0
SERIAL = 1234567890123456
#: The last field is the same in every firmware release. The version is in the reply to SYSInfoPB?.
IDENTITY = "DAQiFi,Nq1,{serial:X},01-02"
FIRMWARE = "3.10.0"


class SimulatedBoard:
    """Answers on a virtual serial port until ``close()``."""

    def __init__(self, serial: int = SERIAL) -> None:
        import pty
        import tty

        self._serial = serial
        self._identity = IDENTITY.format(serial=serial)
        self._board, self._client = pty.openpty()
        tty.setraw(self._client)
        os.set_blocking(self._board, False)
        #: The name that a program connects to, for example /dev/pts/3.
        self.port = os.ttyname(self._client)
        self._enabled = set()
        self._outputs = 0
        #: What is connected to the digital lines, one bit for each.
        self.inputs = 0
        self._sends_lines = False
        #: Where a stream goes: 0 is USB, 1 WiFi, 2 the SD card, 3 USB and the SD card.
        self.interface = 0
        self._directions = 0
        self._power = 0  # standby
        self._errors = []
        self._format = 0
        self._rate = 0  # 0: no stream runs
        self._due = 0.0
        self._start = time.monotonic()
        self._received = b""
        self._stopping = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stopping.set()
        self._thread.join()
        os.close(self._board)
        os.close(self._client)

    def __enter__(self) -> "SimulatedBoard":
        return self

    def __exit__(self, *_) -> None:
        self.close()

    @property
    def is_streaming(self) -> bool:
        return self._rate > 0

    def volts(self, channel: int, seconds: float) -> float:
        """What an input measures at a moment."""
        return 2.5 + 2 * math.sin(2 * math.pi * seconds / (1 + channel))

    def _run(self) -> None:
        while not self._stopping.is_set():
            self._wait_and_read([], 0.002)
            *lines, self._received = re.split(rb"[\r\n]", self._received)
            for line in lines:
                if line.strip():
                    self._answer(line.decode("ascii", "replace").strip())
            # A command that came in while the port was full goes first.
            while (self._rate and time.monotonic() >= self._due
                    and not re.search(rb"[\r\n]", self._received) and not self._stopping.is_set()):
                self._send_record()

    def _wait_and_read(self, writers: list, seconds: float) -> bool:
        """Takes what came in. True when one of ``writers`` has room."""
        import select

        readable, writable, _ = select.select([self._board], writers, [], seconds)
        if readable:
            self._received += os.read(self._board, 4096)
        return bool(writable)

    def _write(self, data: bytes) -> None:
        """Waits while the port is full, but not after ``close()``.

        Commands are taken in meanwhile: a program can wait for them to leave
        its side before it reads on.
        """
        while data and not self._stopping.is_set():
            if self._wait_and_read([self._board], 0.05):
                try:
                    data = data[os.write(self._board, data):]
                except BlockingIOError:
                    pass

    def _send(self, text: str) -> None:
        self._write((text + "\r\n").encode("ascii"))

    def _refuse(self, code: int, reason: str) -> None:
        self._errors.append(f'{code},"{reason}"')
        self._send(f'**ERROR: {code}, "{reason}"')

    def _answer(self, line: str) -> None:
        name, _, value = line.partition(" ")
        name = name.upper()
        if name == "*IDN?":
            self._send(self._identity)
        elif name == "*IDN?;:STATUS:OPERATION:CONDITION?":
            self._send(f"{self._identity};{16 if self._rate else 0}")
        elif name == "SYSTEM:STREAM:STOP":
            self._rate = 0
        elif name == "SYSTEM:STREAM:INTERFACE?":
            self._send(str(self.interface))
        elif name == "SYSTEM:SYSINFOPB?":
            self._send_info()
        elif name == "SYSTEM:ERROR?":
            self._send(self._errors.pop(0) if self._errors else '0,"No error"')
        elif name == "SYSTEM:POWER:STATE?":
            self._send(str(self._power))
        elif name == "DIO:PORT:STATE":
            self._outputs = self._port_value(value, self._outputs)
        elif self._rate:
            self._refuse(-221, "Settings conflict")
        elif name in ("SYSTEM:ECHO", "SYSTEM:STREAM:INTERFACE"):
            pass
        elif name == "SYSTEM:STREAM:FORMAT":
            self._format = int(value)
        elif name == "SYSTEM:STREAM:START":
            self._start_stream(int(value))
        elif name == "SYSTEM:POWER:STATE":
            self._power = int(value)
        elif name == "ENABLE:VOLTAGE:DC":
            self._enabled = {i for i in range(INPUTS) if int(value) >> i & 1}
        elif name == "ENABLE:VOLTAGE:DC?":
            self._send(str(sum(1 << i for i in self._enabled)))
        elif name == "CONFIGURE:ADC:CHANNEL?":
            self._send("1" if int(value) in self._enabled else "0")
        elif name == "CONFIGURE:ADC:CHANNEL":
            channel, state = (int(part) for part in value.split(","))
            (self._enabled.add if state else self._enabled.discard)(channel)
        elif name == "DIO:PORT:DIRECTION?":
            self._send(str(self._directions))
        elif name == "DIO:PORT:DIRECTION":
            self._directions = self._port_value(value, self._directions)
        elif name == "DIO:PORT:STATE?":
            self._send(str(self._levels()))
        elif name == "DIO:PORT:ENABLE":
            self._sends_lines = value == "1"
        else:
            self._refuse(-113, "Undefined header")

    def _levels(self) -> int:
        return self._outputs & self._directions | self.inputs & ~self._directions

    def _send_info(self) -> None:
        self._send_message(
            device_pn="Nq1", device_sn=self._serial, device_fw_rev=FIRMWARE, timestamp_freq=TICK_HZ,
            analog_in_port_num=INPUTS, analog_in_res=RESOLUTION, analog_in_port_range=[RANGE] * INPUTS,
            digital_port_num=LINES,
        )

    def _send_message(self, **fields) -> None:
        from daqifi._internal.proto.DaqifiOutMessage_pb2 import DaqifiOutMessage

        message = DaqifiOutMessage(**fields).SerializeToString()
        length, size = b"", len(message)
        while size > 127:
            length += bytes([size & 127 | 128])
            size >>= 7
        self._write(length + bytes([size]) + message)

    @staticmethod
    def _port_value(value: str, old: int) -> int:
        """``<all lines>``, or ``<line>,<state>`` for one of them."""
        parts = [int(part) for part in value.split(",")]
        if len(parts) == 1:
            return parts[0]
        line, state = parts
        return old | 1 << line if state else old & ~(1 << line)

    def _start_stream(self, rate: int) -> None:
        if self._format not in (0, 1):
            self._refuse(-221, "Settings conflict")  # CSV is not simulated.
            return
        if self._format == 1:
            self._send(json.dumps({"meta": {"dev": "Nyquist NQ1", "tick_hz": TICK_HZ}}))
        self._rate = rate
        self._due = time.monotonic()

    def _send_record(self) -> None:
        seconds = self._due - self._start
        self._due += 1 / self._rate
        if self._format == 0:
            self._send_message(
                msg_time_stamp=int(seconds * TICK_HZ) % 2**32,
                analog_in_data=[round(self.volts(c, seconds) / RANGE * RESOLUTION) for c in sorted(self._enabled)],
                digital_data=self._levels().to_bytes(2, "little") if self._sends_lines else b"",
            )
            return
        self._send(json.dumps({
            "ts": int(seconds * TICK_HZ) % 2**32,
            "ai": [{"ch": c, "val": round(self.volts(c, seconds), 4)} for c in sorted(self._enabled)],
        }))


def main() -> int:
    argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter).parse_args()
    if os.name == "nt":
        print("The simulated board needs Linux or macOS.", file=sys.stderr)
        return 1
    with SimulatedBoard() as board:
        print(f"A simulated Nyquist 1 is at {board.port}. Stop it with Ctrl+C.", flush=True)
        try:
            threading.Event().wait()
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
