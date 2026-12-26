"""A live protobuf stream's short analog frame (#308).

Firmware leaves a channel out of a frame when it has no valid sample on that
tick; from 3.10.0 the frame says which enabled channels it holds
(``analog_in_data_mask``, field 76; bit j = the j-th enabled channel). Before
this, ``StreamManager`` dropped every short frame, silently. Now a frame with
a mask that fits is placed on its own channels, the absent channel visibly
absent (``sample[ch]`` reads NaN, never 0 or the last value), and every frame
still dropped is counted in ``short_frames_dropped`` and logged once.

Cases follow daqifi-core's live decoder (daqifi/daqifi-core#1272) where the
libraries agree. One deliberate difference: daqifi-core reads a short frame
WITHOUT a mask by position once the stream has started; python-core drops it
and counts it, because read by position its values land on the wrong
channels.
"""
import logging
import math
import threading

import pytest
from google.protobuf.internal.encoder import _VarintBytes

from daqifi._internal.comm import SerialInterface
from daqifi._internal.proto.DaqifiOutMessage_pb2 import DaqifiOutMessage
from daqifi.streaming import StreamManager


def _decoder(device_channels, channels=None) -> StreamManager:
    comm = SerialInterface("TEST-NOT-A-PORT", timeout=0.3)
    stream = StreamManager(comm, channels=list(channels or []), sample_rate=10, format=0)
    stream._device_channels = list(device_channels)
    if not channels:
        stream._channels = list(device_channels)
    stream._tick_rate_hz = 1000
    return stream


def _msg(values, mask=0, ts=1000) -> DaqifiOutMessage:
    m = DaqifiOutMessage(msg_time_stamp=ts, analog_in_data=list(values))
    if mask:
        m.analog_in_data_mask = mask
    return m


def test_a_masked_short_frame_puts_each_value_on_its_own_channel() -> None:
    # Bit j is the j-th enabled channel, not channel j: 0b110 is AI5 and AI7.
    stream = _decoder([0, 5, 7])
    (sample,) = stream._samples_from_pb_message(_msg([201, 301], mask=0b110))
    assert sample.channels == {5: 201.0, 7: 301.0}
    (sample,) = stream._samples_from_pb_message(_msg([102, 302], mask=0b101))
    assert sample.channels == {0: 102.0, 7: 302.0}
    assert stream.short_frames_dropped == 0


def test_the_absent_channel_is_visibly_absent() -> None:
    stream = _decoder([0, 5, 7])
    (sample,) = stream._samples_from_pb_message(_msg([201, 301], mask=0b110))
    assert 0 not in sample.channels
    assert math.isnan(sample[0])  # never a fake 0 V or the last value


def test_a_full_frame_is_unchanged() -> None:
    stream = _decoder([0, 5, 7])
    (sample,) = stream._samples_from_pb_message(_msg([100, 200, 300]))
    assert sample.channels == {0: 100.0, 5: 200.0, 7: 300.0}
    assert stream.short_frames_dropped == 0


def test_the_callers_selection_still_applies_to_a_masked_frame() -> None:
    stream = _decoder([0, 5, 7], channels=[7])
    (sample,) = stream._samples_from_pb_message(_msg([201, 301], mask=0b110))
    assert sample.channels == {7: 301.0}
    # A masked frame without any wanted channel gives no sample, and is not a drop.
    assert stream._samples_from_pb_message(_msg([100, 200], mask=0b011)) == []
    assert stream.short_frames_dropped == 0


def test_a_short_frame_without_a_mask_is_dropped_counted_and_logged_once(caplog) -> None:
    # Firmware before 3.10.0 sends no mask, so which channel is missing cannot
    # be told: the frame is dropped, never read by position.
    stream = _decoder([0, 5, 7])
    with caplog.at_level(logging.WARNING, logger="daqifi.streaming"):
        assert stream._samples_from_pb_message(_msg([201, 301])) == []
        assert stream._samples_from_pb_message(_msg([202])) == []
    assert stream.short_frames_dropped == 2
    logged = [r for r in caplog.records if "short_frames_dropped" in r.getMessage()]
    assert len(logged) == 1


@pytest.mark.parametrize(
    "values, mask",
    [
        ([201, 301], 0b111),        # three channels named, two values held
        ([201, 301], 0b010),        # one channel named, two values held
        ([201, 301], 0b1010),       # names a fourth enabled channel; there are three
        ([100, 200, 300], 0b011),   # a full frame, but the mask says otherwise
    ],
)
def test_a_mask_that_disagrees_with_the_frame_is_not_trusted(values, mask) -> None:
    stream = _decoder([0, 5, 7])
    assert stream._samples_from_pb_message(_msg(values, mask)) == []
    assert stream.short_frames_dropped == 1


def test_a_masked_frame_keeps_its_timestamp() -> None:
    stream = _decoder([0, 5, 7])
    (sample,) = stream._samples_from_pb_message(_msg([201, 301], mask=0b110, ts=2500))
    assert sample.timestamp == pytest.approx(2.5)


# ---- end to end, through the reader thread ---------------------------------

class _FakeSerial:
    out_waiting = 0

    def __init__(self, enabled_mask, on_start):
        self.is_open = True
        self.rx = bytearray()
        self.lock = threading.Lock()
        self.enabled_mask = enabled_mask
        self.on_start = on_start

    def write(self, data):
        command = data.decode().strip()
        with self.lock:
            if command == "ENABle:VOLTage:DC?":
                self.rx += f"{self.enabled_mask}\r\n".encode()
            elif command.startswith("SYSTem:ERRor?"):
                self.rx += b'0,"No error"\r\n'
            elif "STREAM:START" in command.upper():
                self.rx += self.on_start
        return len(data)

    def flush(self):
        pass

    @property
    def in_waiting(self):
        with self.lock:
            return len(self.rx)

    def read(self, n):
        with self.lock:
            out = bytes(self.rx[:n])
            del self.rx[:n]
            return out

    def close(self):
        self.is_open = False


def _wire(*messages) -> bytes:
    out = b""
    for m in messages:
        body = m.SerializeToString()
        out += _VarintBytes(len(body)) + body
    return out


def test_a_stream_delivers_masked_frames_and_counts_the_rest_per_session() -> None:
    # Enabled channels 0, 5, 7 (mask 0b1010_0001).
    frames = _wire(
        _msg([100, 200, 300], ts=1000),
        _msg([201, 301], mask=0b110, ts=1010),
        _msg([202, 302], ts=1020),            # no mask: dropped, counted
        _msg([103, 203, 303], ts=1030),
    )
    comm = SerialInterface("TEST-NOT-A-PORT", timeout=0.3)
    comm._serial = _FakeSerial(0b1010_0001, frames)
    stream = StreamManager(comm, channels=[], sample_rate=10, format=0)
    stream.start()
    samples = stream.read(3, timeout=2.0)
    stream.stop()
    assert [s.channels for s in samples] == [
        {0: 100.0, 5: 200.0, 7: 300.0},
        {5: 201.0, 7: 301.0},
        {0: 103.0, 5: 203.0, 7: 303.0},
    ]
    assert stream.short_frames_dropped == 1
    # A new session starts its own count.
    comm._serial.on_start = b""
    stream.start()
    stream.stop()
    assert stream.short_frames_dropped == 0


def test_the_async_stream_reports_the_same_count() -> None:
    # Audit round 2: create_stream(async_mode=True) returns an
    # AsyncStreamManager, which had no short_frames_dropped.
    from daqifi.streaming import AsyncStreamManager

    comm = SerialInterface("TEST-NOT-A-PORT", timeout=0.3)
    stream = AsyncStreamManager(comm, channels=[0, 5, 7])
    inner = stream._stream
    inner._device_channels = [0, 5, 7]
    inner._tick_rate_hz = 1000
    assert stream.short_frames_dropped == 0
    inner._samples_from_pb_message(_msg([201, 301]))
    assert stream.short_frames_dropped == 1
