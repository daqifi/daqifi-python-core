"""
Data streaming for DAQiFi Nyquist devices.

Provides real-time data acquisition with support for multiple channels,
configurable sample rates, and data export.
"""

import logging
import math
import time
import threading
from collections import deque
from typing import List, Dict, Optional, Callable, Any, Deque, Tuple
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum

from ._internal.comm import (SEND_DRAIN_TIMEOUT_S, SerialInterface,
                             drain_output_bounded)
from ._internal.analog_mask import mask_fits, mask_positions
from ._internal.serial_read import read_backlog, uses_blocking_read
from ._internal import scpi
from .communication import ProtobufMessageParser
from .exceptions import CommandError, ConfigurationError

_LOGGER = logging.getLogger(__name__)

# A poll that took a complete record which gave no sample (see
# StreamManager._poll_sample): not idle, so no wait before the next poll.
_SKIPPED = object()

# Samples a StreamManager keeps in its buffer by default (about 100 s at
# 1 kHz): enough to export a recent window, bounded so a long-running stream
# can't exhaust memory. Pass buffer_size=None for an unbounded buffer.
DEFAULT_BUFFER_SIZE = 100_000


def _json_object_bounds(buf: str) -> Optional[Tuple[int, int]]:
    """(start, end) of the first complete ``{...}`` object in ``buf`` by brace
    depth, or None when there is no ``{`` or the object is not complete."""
    start = buf.find('{')
    if start == -1:
        return None
    depth = 0
    for i in range(start, len(buf)):
        if buf[i] == '{':
            depth += 1
        elif buf[i] == '}':
            depth -= 1
            if depth == 0:
                return start, i + 1
    return None

class StreamState(Enum):
    """Streaming state"""
    STOPPED = "STOPPED"
    RUNNING = "RUNNING"
    PAUSED = "PAUSED"
    ERROR = "ERROR"



# How long a reader waits when a poll found nothing to deliver. Short enough
# to keep up with the firmware's fastest rates; a reader never waits while
# samples are waiting (#192).
_IDLE_POLL_SECONDS = 0.001

#: How long stop() waits for the callback worker beyond its drain: the
#: callback running when stop() came may still have to return.
_STOP_JOIN_TIMEOUT_S = 2.0
#: stop()'s default ``drain_timeout`` (pc#328): how long the callback keeps
#: receiving the whole records that already reached the host. Measured on a
#: Nyquist NQ1: a callback at ~80 % duty was 2.4 s behind at stop().
_STOP_DRAIN_DEFAULT_S = 5.0
#: How long the worker may spend counting the records it discards at stop()
#: (it parses them without delivering); past it the record count is unknown
#: and only the bytes are reported.
_DISCARD_COUNT_BUDGET_S = 0.5
#: How long the port reader keeps reading after stop() is called, when the
#: callback gets a drain (pc#328 r6): a stop() that landed just after a read
#: no longer leaves in the port what reached the PC a moment later. Its last
#: read starts at least this long after the call, so what reached the PC
#: within it is delivered; nothing is promised for records still on the
#: board. Counted within drain_timeout (never longer than it). For scale:
#: on one PC with one Nyquist board and an idle callback, records reached
#: the host 2.0 to 3.6 ms after they were made.
_STOP_SETTLE_S = 0.02


#: How long stop() waits for the port reader (pc#328) to end: several of its
#: reads, each bounded by the port's read timeout (50 ms on Windows).
_READER_JOIN_TIMEOUT_S = 0.5
#: Callback mode's host queue limit (pc#328): about 85 s of the fastest
#: legacy stream (16-ch CSV at 2.6 kHz, ~760 KB/s), so only a callback that
#: falls behind for over a minute reaches it. Past it, incoming data is
#: dropped (counted in StreamManager.dropped_bytes) rather than held.
_HOST_QUEUE_CAP_BYTES = 64 * 1024 * 1024
#: The most a parser takes from the host queue at once, so its own buffer
#: stays small and a record scan does not grow with the backlog.
_HOST_TAKE_BYTES = 64 * 1024
#: Marks, in the host queue, where dropped bytes were.
_GAP = object()


class _PortReader:
    """Callback mode's only reader of the port (pc#328).

    A thread that keeps one read_backlog() read pending (on Windows the
    large read measured not to lose USB packets) and queues what it reads
    in host memory; the streaming worker only parses. Before, the worker
    read the port itself between callbacks, so a slow callback left the
    port unread and the device dropped samples (board: 1,350 at 2.6 kHz CSV
    with a 0.3 ms callback). The queue is bounded by _HOST_QUEUE_CAP_BYTES;
    past it a read chunk is dropped, counted, logged once per episode, and
    a gap marker tells the parser not to join the records on either side.
    A read error ends the reader and is raised to the worker once the
    queue is empty."""

    def __init__(self, port: Any, cap: Optional[int] = None):
        self._port = port
        self._cap = _HOST_QUEUE_CAP_BYTES if cap is None else cap
        self._lock = threading.Lock()
        self._items: Deque[Any] = deque()   # bytes chunks and _GAP marks
        self._size = 0
        self._gap_open = False      # the last chunk was dropped
        self._episode: Optional[int] = None   # bytes dropped this episode
        self._stop = threading.Event()
        self._error: Optional[BaseException] = None
        self.dropped_bytes = 0
        #: time.perf_counter() when its latest read returned (stop() timing).
        self.last_read_end: Optional[float] = None
        # perf_counter() a read must have STARTED at or after before the
        # reader ends on a stop; None ends it at its next check (stop()).
        self._settle_until: Optional[float] = None
        self._thread = threading.Thread(
            target=self._run, name="daqifi-port-reader", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self, timeout: float, settle_s: float = 0.0) -> None:
        """Ask the reader to end and wait up to ``timeout`` (plus
        ``settle_s``) for it. With ``settle_s`` > 0 it first goes on reading
        until a read that started at least ``settle_s`` after this call has
        returned, so what reached the port in that time is queued too
        (pc#328 r6). A read error still ends it at once."""
        if settle_s > 0:
            # Published before the flag: the reader reads it after seeing it.
            self._settle_until = time.perf_counter() + settle_s
        self._stop.set()
        thread = self._thread
        if thread is not threading.current_thread() and thread.ident is not None:
            try:
                thread.join(timeout + max(settle_s, 0.0))
            except RuntimeError:
                # ident is set before CPython marks the thread started, and
                # join() refuses it then. Its stop flag is already set, so
                # it ends at its first check without reading.
                pass

    def is_alive(self) -> bool:
        return self._thread.is_alive()

    @property
    def queued_bytes(self) -> int:
        with self._lock:
            return self._size

    @property
    def error(self) -> Optional[BaseException]:
        """The read error that ended the reader, if one did."""
        return self._error

    def _run(self) -> None:
        started: Optional[float] = None   # when the latest read started
        while True:
            if self._stop.is_set():
                until = self._settle_until
                if until is None or (started is not None and started >= until):
                    return
            started = time.perf_counter()
            try:
                data = read_backlog(self._port)
            except Exception as e:                    # noqa: BLE001
                self._error = e      # raised to the worker by raise_if_failed
                return
            self.last_read_end = time.perf_counter()
            if data:
                self._put(bytes(data))
            else:
                time.sleep(_IDLE_POLL_SECONDS)

    def _put(self, data: bytes) -> None:
        started = False
        with self._lock:
            if self._size + len(data) > self._cap:
                self.dropped_bytes += len(data)
                if not self._gap_open:
                    self._items.append(_GAP)
                    self._gap_open = True
                if self._episode is None:
                    self._episode = 0
                    started = True
                self._episode += len(data)
            else:
                self._items.append(data)
                self._size += len(data)
                self._gap_open = False
        if started:
            _LOGGER.warning(
                "Stream host queue full (%d MiB): the callback is not keeping "
                "up, so incoming data is dropped until it does; "
                "StreamManager.dropped_bytes counts it", self._cap >> 20)

    def take(self, limit: int = _HOST_TAKE_BYTES):
        """-> (gap, data): up to ``limit`` queued bytes, never across a gap.
        ``gap`` is True when bytes were dropped right before ``data``."""
        ended = None
        with self._lock:
            gap = bool(self._items) and self._items[0] is _GAP
            if gap:
                self._items.popleft()
            out = bytearray()
            while (self._items and self._items[0] is not _GAP
                   and len(out) < limit):
                chunk = self._items.popleft()
                room = limit - len(out)
                if len(chunk) > room:
                    self._items.appendleft(chunk[room:])
                    chunk = chunk[:room]
                out += chunk
                self._size -= len(chunk)
            if self._episode is not None and self._size <= self._cap // 2:
                ended, self._episode = self._episode, None
        if ended is not None:
            _LOGGER.warning(
                "Stream host queue has room again: %d bytes were dropped in "
                "that episode (%d so far this session)", ended,
                self.dropped_bytes)
        return gap, bytes(out)

    def raise_if_failed(self) -> None:
        """Raise the reader's error once everything it read was taken."""
        if self._error is None:
            return
        with self._lock:
            if self._items:
                return
        raise CommandError(
            f"Failed to read the stream: {self._error}") from self._error


class _SessionStop(threading.Event):
    """One streaming session's stop request, for its callback worker.

    Set by stop(). ``drain`` says whether the worker delivers the whole
    records already buffered before it ends: True when stop() came from
    another thread, False when the callback itself called stop() (the
    caller stopped after the sample it had; as before, nothing more
    follows). ``drain_timeout`` is the caller's drain_timeout and
    ``settle_s`` the part of it the port reader already spent reading after
    the call (pc#328 r6); the delivery may take the rest, counted from when
    the worker sees this event set.
    ``returned`` is set when stop() stops waiting for the worker, and no
    callback starts after it."""

    def __init__(self):
        super().__init__()
        self.drain = True
        self.drain_timeout = _STOP_DRAIN_DEFAULT_S
        self.settle_s = 0.0
        self.returned = threading.Event()

# The device's timestamp tick counter is an unsigned 32-bit value.
_TICK_RANGE = 1 << 32
_TICK_HALF_RANGE = 1 << 31
_TICK_MASK = _TICK_RANGE - 1

@dataclass
class Sample:
    """Single sample across all enabled channels.

    ``timestamp`` is **device-relative seconds** in the common decode
    paths — the JSON / CSV parsers compute it as ``ts / tick_hz`` from
    the firmware's tick counter. It is NOT UNIX epoch seconds; feeding
    it directly to ``datetime.fromtimestamp`` yields 1970-era values.
    Only the fallback paths (no ``tick_hz`` known yet, or the protobuf
    decoder) populate it with ``time.time()``. The per-channel dispatch
    pipeline anchors it against wall-clock at first sample to recover a
    real epoch — see :meth:`StreamManager._dispatch_per_channel`. If
    you need a wall-clock time from a Sample directly, use the per-
    channel ``DataSample.timestamp`` instead.
    """
    timestamp: float
    channels: Dict[int, float]  # Channel ID -> voltage
    # How a JSON/CSV record's values were read (the firmware's rule, as for
    # SD logs): "volts" (written with decimals, the firmware's default),
    # "millivolts" or "raw" (integers, as integer_units said), or
    # "raw-assumed" (integers read as raw ADC codes because nobody said;
    # that case warns). Raw codes are unscaled: the live stream carries no
    # calibration. None for protobuf samples.
    units: Optional[str] = None

    def __getitem__(self, channel: int) -> float:
        """Get channel value by index; NaN when this sample has no value for
        the channel (it wasn't in the record), never a fake 0 V."""
        return self.channels.get(channel, math.nan)

    def __repr__(self) -> str:
        ch_str = ", ".join(f"{ch}:{val:.3f}" for ch, val in sorted(self.channels.items()))
        return f"Sample(t={self.timestamp:.3f}, {ch_str})"


@dataclass
class SampleBuffer:
    """Buffer of samples.

    ``max_samples`` bounds it: once it holds more than ``max_samples`` plus a
    tenth again, the oldest samples are dropped down to ``max_samples`` (in
    chunks, so adding stays cheap). None keeps every sample.

    A streaming thread may add samples while another thread exports them.
    Adding and clearing hold the buffer's lock, and every export works on one
    snapshot of the samples taken under it, so a trim during an export can't
    pair a value with another sample's timestamp.
    """
    samples: List[Sample] = field(default_factory=list)
    channels: List[int] = field(default_factory=list)
    sample_rate: float = 0.0
    start_time: Optional[float] = None
    max_samples: Optional[int] = None

    def __post_init__(self) -> None:
        # Not a dataclass field: asdict(), deepcopy and pickle must not
        # reach it (a lock can't be copied); each copy gets its own.
        self._lock = threading.Lock()

    def __getstate__(self) -> Dict[str, Any]:
        state = dict(self.__dict__)
        state.pop("_lock", None)
        return state

    def __setstate__(self, state: Dict[str, Any]) -> None:
        self.__dict__.update(state)
        self._lock = threading.Lock()

    def add_sample(self, sample: Sample):
        """Add sample to buffer"""
        with self._lock:
            if self.start_time is None:
                self.start_time = sample.timestamp
            self.samples.append(sample)
            if self.max_samples is not None:
                excess = len(self.samples) - self.max_samples
                if excess > max(1, self.max_samples // 10):
                    del self.samples[:excess]

    def clear(self):
        """Clear buffer"""
        with self._lock:
            self.samples.clear()
            self.start_time = None

    def snapshot(self) -> "Tuple[Optional[float], List[Sample]]":
        """``(start_time, samples)`` as of one moment: a copy taken under
        the buffer's lock, safe to iterate while samples are added."""
        with self._lock:
            return self.start_time, list(self.samples)

    def __len__(self) -> int:
        return len(self.samples)

    def __getitem__(self, index: int) -> Sample:
        return self.samples[index]

    def __iter__(self):
        return iter(self.snapshot()[1])

    def get_channel_data(self, channel: int) -> List[float]:
        """
        Get all data for a specific channel.

        Args:
            channel: Channel index

        Returns:
            List of voltage values (NaN where a sample has no value for it)
        """
        return [sample[channel] for sample in self.snapshot()[1]]

    def get_timestamps(self) -> List[float]:
        """
        Get all timestamps.

        Returns:
            List of timestamps (seconds since start)
        """
        start, samples = self.snapshot()
        return _relative_timestamps(start, samples)

    def to_dict(self) -> Dict[str, Any]:
        """
        Export to dictionary.

        Returns:
            Dictionary with timestamps and channel data (NaN where a sample
            has no value for a channel)
        """
        start, samples = self.snapshot()
        result = {
            'timestamps': _relative_timestamps(start, samples),
            'sample_rate': self.sample_rate,
            'num_samples': len(samples),
        }

        for ch in self.channels:
            result[f'channel_{ch}'] = [sample[ch] for sample in samples]

        return result

    def to_csv(self, filename: str, include_header: bool = True):
        """
        Export to CSV file.

        Args:
            filename: Output filename
            include_header: Include column headers

        Example:
            buffer.to_csv("data.csv")
        """
        import csv

        start, samples = self.snapshot()
        with open(filename, 'w', newline='') as f:
            writer = csv.writer(f)

            # Write header
            if include_header:
                header = ['timestamp'] + [f'channel_{ch}' for ch in sorted(self.channels)]
                writer.writerow(header)

            # Write data: each row from one sample of the same snapshot
            for ts, sample in zip(_relative_timestamps(start, samples), samples):
                row = [ts]
                for ch in sorted(self.channels):
                    row.append(sample[ch])
                writer.writerow(row)

    def to_json(self, filename: str):
        """
        Export to JSON file.

        Args:
            filename: Output filename

        Example:
            buffer.to_json("data.json")
        """
        import json

        # A missing value is NaN for numeric use, but bare NaN isn't JSON:
        # write it as null, and refuse any other non-finite value.
        data = {
            key: ([None if isinstance(v, float) and math.isnan(v) else v for v in value]
                  if isinstance(value, list) else value)
            for key, value in self.to_dict().items()
        }
        with open(filename, 'w') as f:
            json.dump(data, f, indent=2, allow_nan=False)

    def to_dataframe(self):
        """
        Export to pandas DataFrame.

        Returns:
            pandas.DataFrame with timestamps and channel data

        Raises:
            ImportError: If pandas not installed

        Example:
            df = buffer.to_dataframe()
            df.plot()
        """
        try:
            import pandas as pd
        except ImportError:
            raise ImportError("pandas is required for DataFrame export. Install with: pip install pandas")

        data = self.to_dict()
        return pd.DataFrame(data)


def _relative_timestamps(start: Optional[float], samples: List[Sample]) -> List[float]:
    """Seconds since ``start`` for each of ``samples`` (empty without one)."""
    if start is None:
        return []
    return [s.timestamp - start for s in samples]


# Prompt forms that may lead the START reply, longest first so a prompt line
# is taken with its CR LF as a unit: the firmware's "DAQIFI> " (microrl
# _PROMPT_DEFAULT), and the same on a line of its own.
_CONSOLE_PROMPTS = (b"DAQIFI> \r\n", b"DAQIFI>\r\n", b"DAQIFI> ", b"DAQIFI>")


_LIVE_INTEGER_UNITS_WARNING = (
    "Live stream analog values are integers, read as raw ADC codes "
    "(unscaled). If the device streams at voltage precision 0 they are "
    "millivolts: pass integer_units='millivolts' to the stream, or "
    "integer_units='raw' to confirm and silence this "
    "(daqifi-nyquist-firmware#1179)."
)


def _csv_value(text: str):
    """A CSV value as written: int for an integer, float for a decimal."""
    text = text.strip()
    try:
        return int(text)
    except ValueError:
        value = float(text)
        if not math.isfinite(value):
            raise ValueError(f"non-finite CSV value {text!r}")
        return value


class StreamManager:
    """
    Manages data streaming from Nyquist device.

    Provides blocking and callback-based streaming with configurable
    sample rates and channel selection.
    """

    # Maximum size of the protobuf decode buffer before forced trim.
    # 1 MiB is ~200x the largest realistic single PB streaming frame
    # (well under 1 KB on observed firmware); past this point the
    # wire is desynced, not just slow. Class-level constant so tests
    # can monkey-patch without crafting MiB-sized fixtures.
    _PB_BUFFER_HARD_CAP = 1024 * 1024

    def __init__(
        self,
        comm: SerialInterface,
        channels: List[int],
        sample_rate: int = 1000,
        format: int = 1,
        per_channel_dispatch: Optional[Callable[[int, float, float], None]] = None,
        buffer_size: Optional[int] = DEFAULT_BUFFER_SIZE,
        integer_units: Optional[str] = None,
        on_recording_change: Optional[Callable[[], None]] = None,
    ):
        """
        Initialize stream manager.

        Args:
            comm: Serial communication interface
            channels: List of channel indices to stream
            sample_rate: Sample rate in Hz (default 1000)
            format: Streaming format - 0=ProtoBuf, 1=JSON (default), 2=CSV
            per_channel_dispatch: Optional callback invoked once per
                channel value in every produced :class:`Sample`. Signature:
                ``(channel_index, value, epoch_seconds) -> None`` where
                ``epoch_seconds`` is wall-clock time anchored against the
                first sample's relative timestamp (see
                :meth:`_dispatch_per_channel`). When set (typically by
                :meth:`NyquistDevice.create_stream`), the streaming thread
                fans the sample out to per-channel ``SampleReceived``
                handlers without callers having to wire dispatch
                themselves. Closes daqifi-python-core#107.
            buffer_size: Most samples :attr:`buffer` keeps (the newest);
                older ones are dropped so a long-running stream can't
                exhaust memory. Default :data:`DEFAULT_BUFFER_SIZE`; None
                keeps all.
            integer_units: What integer JSON/CSV values mean. The firmware
                writes volts with decimals by default (VoltagePrecision >=
                1), integer millivolts at precision 0, and integer raw ADC
                codes in raw mode, and the stream doesn't say which integer
                form it is. "millivolts" or "raw" says; None reads integers
                as raw codes and warns once per session. Decimal values are
                volts either way.
            on_recording_change: Optional callback fired when a recording
                starts or stops, i.e. at the top of :meth:`start` and
                :meth:`stop`.

                ⛔ Exists because streaming to the SD card CHANGES WHAT IS
                ON THE CARD while carrying no ``sd_`` in its name: an
                enumeration of SD-named methods could not see it, and
                :meth:`NyquistDevice.sd_get_file_size` then reported a
                length from before the recording. This manager holds a
                SerialInterface, not the device, so it cannot reach that
                cache itself.

                Set by :meth:`NyquistDevice.create_stream`; default None,
                so every other construction is unchanged.
        """
        if buffer_size is not None and buffer_size <= 0:
            raise ValueError("buffer_size must be positive (or None for unbounded).")
        from .sdcard import _INTEGER_UNITS

        if integer_units not in _INTEGER_UNITS:
            raise ValueError(
                "integer_units must be None, 'raw' or 'millivolts' "
                f"(got {integer_units!r})"
            )
        self._integer_units = integer_units
        self._value_reader = self._new_value_reader()
        self._comm = comm
        self._on_recording_change = on_recording_change
        self._channels = channels
        self._sample_rate = sample_rate
        self._format = format
        self._state = StreamState.STOPPED
        self._buffer = SampleBuffer(
            channels=channels, sample_rate=sample_rate, max_samples=buffer_size
        )
        self._callback: Optional[Callable[[Sample], None]] = None
        self._per_channel_dispatch = per_channel_dispatch
        # Anchor for relative-device-time → wall-clock conversion in
        # _dispatch_per_channel. Lazily set on the first dispatched
        # sample. Sample.timestamp is device-relative seconds in the
        # common path (ts/tick_hz) and only falls back to time.time()
        # when the firmware tick rate hasn't arrived yet — anchoring at
        # first dispatch handles both. _dispatch_last_sample_ts tracks
        # the previous sample's relative timestamp so the re-anchor
        # guard fires on per-sample anomalies (a single backwards step
        # or a >60s jump from one sample to the next), not on
        # cumulative elapsed time — Qodo PR #142 pass 5 #4 caught the
        # cumulative-delta version which would re-anchor every 60s on a
        # healthy stream.
        self._dispatch_sample_base: Optional[float] = None
        self._dispatch_epoch_base: Optional[float] = None
        self._dispatch_last_sample_ts: Optional[float] = None
        self._thread: Optional[threading.Thread] = None
        self._stop_event = _SessionStop()
        # Callback mode's port reader (pc#328); None in blocking mode. Kept
        # after stop() so dropped_bytes still reads; replaced by start().
        self._reader: Optional[_PortReader] = None
        # A host-queue gap cut a text record: skip to the next line end.
        self._text_resync = False
        # Set by the callback worker while it delivers what is buffered after
        # stop(): the readers then parse only, never read the port.
        self._drain_only = False
        # What the last stop() discarded (pc#328): see the properties.
        self._stop_discarded_bytes = 0
        self._stop_discarded_records: Optional[int] = 0
        # time.perf_counter() marks of the last stop(), for diagnosing what
        # a stop() costs: called, reader_last_read, reader_joined,
        # stop_sent, stop_replied, worker_joined. Not a public interface.
        self._stop_timing: Dict[str, Optional[float]] = {}
        # Whether the device has been sent START and not yet STOP: stop()
        # must still send STOP after a callback error moved the state to
        # ERROR, or the board keeps streaming.
        self._device_streaming = False
        self._read_buffer = ""  # Buffer for partial data (JSON/CSV)
        self._tick_rate_hz = None  # Tick rate from metadata header (for timestamp conversion)
        # The device's tick counter is 32 bits and rolls over (about every
        # 102 s at 42 MHz). Ticks are unwrapped per session; see
        # _unwrap_tick.
        self._last_raw_tick: Optional[int] = None
        self._unwrapped_tick = 0
        # Protobuf decode state. Lazily initialised on the first
        # _read_sample_protobuf call so callers using JSON/CSV pay
        # nothing for the import.
        #
        # _pb_buffer is a bytearray (not bytes) so per-read appends
        # are O(chunk) instead of O(total) — at 50 kHz the bytes
        # path would copy the whole buffer on every poll.
        self._pb_buffer: bytearray = bytearray()
        # An empty channel selection means "all enabled channels", kept as
        # intent across restarts rather than frozen to the first session's.
        self._all_channels = not self._channels
        # Channels enabled on the device when streaming started (ascending),
        # or None before the first start(). See _samples_from_pb_message.
        self._device_channels: Optional[List[int]] = None
        # Protobuf frames whose analog values were dropped because their
        # channels cannot be told (#308); see short_frames_dropped.
        self._short_frames_dropped = 0
        self._pb_parser: Optional[ProtobufMessageParser] = None
        self._pending_pb_samples: Deque[Sample] = deque()
        # Set by a parser when it takes a complete record off its buffer;
        # tells a record that gave no sample (metadata, digital-only,
        # malformed) from a poll that found nothing. See _poll_sample.
        self._consumed_record = False

    def _new_value_reader(self):
        """The firmware value rule (shared with the SD-log parsers); a new
        one per session, so the unspecified-integers warning repeats per
        session."""
        from .sdcard import _FirmwareValueReader

        return _FirmwareValueReader(
            None, self._integer_units, warning=_LIVE_INTEGER_UNITS_WARNING
        )

    @property
    def state(self) -> StreamState:
        """Get current streaming state"""
        return self._state

    @property
    def channels(self) -> List[int]:
        """Get list of channels being streamed"""
        return self._channels.copy()

    @property
    def sample_rate(self) -> int:
        """Get configured sample rate"""
        return self._sample_rate

    @property
    def short_frames_dropped(self) -> int:
        """Protobuf stream frames dropped this session because their channels
        cannot be told (#308): a frame with fewer values than the device has
        enabled channels and no usable ``analog_in_data_mask`` (firmware
        before 3.10.0 sends no mask), or a mask that does not fit its frame.
        A short frame WITH a mask that fits is not dropped: its values go to
        their own channels. Reset by :meth:`start`; the first drop of a
        session is also logged as a warning."""
        return self._short_frames_dropped

    def _drop_short_frame(self, value_count: int, channel_count: int, mask: int) -> None:
        self._short_frames_dropped += 1
        if self._short_frames_dropped == 1:
            _LOGGER.warning(
                "Dropped a protobuf stream frame whose %d analog value(s) "
                "cannot be placed on the %d enabled channel(s) (mask %#x): "
                "an enabled channel had no valid sample that tick and the "
                "frame does not say which. Further drops this session are "
                "counted in StreamManager.short_frames_dropped (#308).",
                value_count, channel_count, mask,
            )

    @property
    def buffer(self) -> SampleBuffer:
        """The newest samples collected this session, at most ``buffer_size``
        (see :class:`SampleBuffer`); cleared by :meth:`start`."""
        return self._buffer

    @property
    def dropped_bytes(self) -> int:
        """Bytes the host dropped in this callback session because the
        callback fell so far behind that the stream's host queue
        (_HOST_QUEUE_CAP_BYTES, 64 MiB) was full (pc#328). The partial
        records on either side of a drop are discarded too. 0 in blocking
        mode; reset by start()."""
        reader = self._reader
        return reader.dropped_bytes if reader is not None else 0

    @property
    def stop_discarded_bytes(self) -> int:
        """Bytes that had reached the host but were discarded at the last
        stop() of a callback session, because its ``drain_timeout`` ran out
        or was 0, or because the callback itself called stop() (pc#328).
        Whitespace at the start and end of the buffered text, such as the
        line end after the last record, is not counted; line ends between
        discarded records are. Logged once as a WARNING when whole records
        were discarded; a lone partial record at the end (the record STOP
        cut short) counts here but is not warned. Set by the worker as it
        ends: read it after stop() returns (if stop() gave up waiting for a
        worker stuck in a callback, it is set when that callback returns);
        reset by start()."""
        return self._stop_discarded_bytes

    @property
    def stop_discarded_records(self) -> Optional[int]:
        """Whole records (samples) among :attr:`stop_discarded_bytes`;
        ``None`` when counting them took longer than 0.5 s
        (``_DISCARD_COUNT_BUDGET_S``) and only the bytes are known. A partial record left at the end counts in the bytes only."""
        return self._stop_discarded_records

    def start(self, callback: Optional[Callable[[Sample], None]] = None):
        """
        Start streaming.

        Args:
            callback: Optional callback function called for each sample
                     Signature: callback(sample: Sample) -> None

        Raises:
            CommandError: If streaming cannot be started
            RuntimeError: If already streaming

        Example:
            # Blocking mode
            stream.start()
            samples = stream.read(num_samples=100)

            # Callback mode
            def on_sample(sample):
                print(sample)
            stream.start(callback=on_sample)
        """
        # The device may be recording to the SD card, which changes what is
        # on it, so a cached listing length is stale. Fired before the state
        # check below, so a redundant call still invalidates.
        if self._on_recording_change is not None:
            self._on_recording_change()
        if self._state == StreamState.RUNNING:
            raise RuntimeError("Streaming already started")
        if ((self._thread is not None and self._thread.is_alive())
                or (self._reader is not None and self._reader.is_alive())):
            # A previous session's worker outlived stop()'s join (a callback
            # still running); a second worker would read the same port and
            # parser buffer.
            raise RuntimeError(
                "The previous streaming thread is still running (its callback "
                "has not returned); wait for it before starting again."
            )

        self._callback = callback
        # A new event per session, not a shared one cleared here: a worker
        # of an earlier session (even one whose thread bootstrap resumes only
        # now) keeps its own, already-set event and never reads again.
        self._stop_event = _SessionStop()
        self._drain_only = False
        self._stop_discarded_bytes = 0
        self._stop_discarded_records = 0
        self._stop_timing = {}
        self._reader = None
        self._text_resync = False
        self._buffer.clear()
        self._value_reader = self._new_value_reader()  # warn once per session
        self._read_buffer = ""  # Clear read buffer (JSON/CSV)
        self._last_raw_tick = None  # a new session unwraps from its own start
        self._short_frames_dropped = 0  # counted per session
        # Clear protobuf decode state for the same reason — leftover
        # bytes from a previous stop()'d session would otherwise be
        # decoded as the start of the new stream, and queued samples
        # from before stop() would surface ahead of any new data
        # (Qodo PR #149 /agentic_review #2). Reset _pb_parser too so
        # every PB lifecycle field clears symmetrically; the parser
        # itself is stateless (a thin wrapper around the factory
        # callable), but re-creating it on demand keeps the lifecycle
        # uniform and trivial to reason about (Qodo /improve pass 2 #2).
        self._pb_buffer.clear()
        self._pending_pb_samples.clear()
        self._pb_parser = None
        # Reset the per-channel dispatch anchor so a stop/start of the
        # same StreamManager instance starts a fresh epoch base. Without
        # this, the previous session's anchor gets reused and downstream
        # epoch_seconds drift by the gap between sessions (Qodo PR #142
        # pass 4 inline finding).
        self._dispatch_sample_base = None
        self._dispatch_epoch_base = None
        self._dispatch_last_sample_ts = None

        try:
            # Verify at least one channel is enabled (firmware bug workaround)
            # Without this check, firmware crashes with TLB exception
            enabled_mask = self._comm.send_query("ENABle:VOLTage:DC?")
            mask = int(enabled_mask)
            # The channels the device will actually send, in ascending
            # order: a protobuf frame's values follow this order, whatever
            # channel list the caller asked for.
            self._device_channels = [bit for bit in range(mask.bit_length()) if mask >> bit & 1]
            enabled_count = len(self._device_channels)
            if self._all_channels:
                # No selection means every enabled channel, re-read on each
                # start (the enabled set may change between sessions); record
                # them so .channels and the buffer's exports name what samples
                # carry.
                self._channels = list(self._device_channels)
                self._buffer.channels = list(self._device_channels)
            if enabled_count == 0:
                raise ConfigurationError(
                    "No ADC channels enabled. Enable at least one channel before streaming.\n"
                    "Example: device.analog_inputs[0].enabled = True"
                )

            # Set streaming format
            # Format: 0=ProtoBuf, 1=JSON, 2=CSV
            self._comm.send_set(scpi.Streaming.FORMAT_SET, self._format)

            # Send SCPI command to start streaming with frequency parameter
            # Don't issue any other commands during streaming (only STReam:STOP allowed)
            start_cmd = f"{scpi.Streaming.START} {self._sample_rate}"
            # Set before sending: if the send fails midway the device may
            # still have started, and a later stop() should send STOP.
            self._device_streaming = True
            response = self._send_start(start_cmd)

            # Validate the START response before transitioning to RUNNING.
            # Without this, a device-side rejection (e.g. unknown command
            # on older firmware that hasn't picked up the SYST:STR:START
            # alias, or an "execution error" from invalid state) would
            # silently leave us in RUNNING and surface later as read()
            # timeouts instead of a clear start failure. (Qodo PR #6
            # pass 1 #2.)
            #
            # NB: use the prefix-checking contains_scpi_error() on a
            # single status line — is_error_response() does a substring
            # scan over the whole buffer and false-positives on stream
            # payload that happens to include the word "ERROR" (Qodo
            # PR #6 pass 2 #1 — regression from the naïve guard above).
            first_line = response
            if scpi.contains_scpi_error([first_line]):
                raise CommandError(
                    f"Streaming START rejected by device: {first_line.strip()!r}"
                )

            self._state = StreamState.RUNNING

            # Start background thread if callback provided
            if callback is not None:
                # From here on only the reader reads the port. Both threads
                # are published before either starts, so stop() can reach
                # whichever of them an interrupt left running.
                reader = _PortReader(self._comm._serial)
                worker = threading.Thread(
                    target=self._streaming_thread, args=(self._stop_event,), daemon=True
                )
                self._reader = reader
                self._thread = worker
                try:
                    reader.start()
                except BaseException:
                    # The worker never started. An interrupt can land after
                    # the reader launched natively; stopping it sets its flag
                    # first, so even a late bootstrap ends without reading.
                    # The session failed, as on any other start error; a
                    # later stop() still sends STOP.
                    reader.stop(_READER_JOIN_TIMEOUT_S)
                    self._state = StreamState.ERROR
                    raise
                # The worker is kept even if its start() raises:
                # its first callback may call stop() and start(), which must
                # see it, and an interrupt can land inside start() after the
                # native thread launched (before it is visibly alive), so
                # "did it start" can't be judged here. A thread that really
                # never started is not alive: start() admits a new worker
                # and stop() drops it without joining.
                worker.start()

        except Exception as e:
            self._state = StreamState.ERROR
            # No reader outlives a failed start (the worker, if it started,
            # ends on its own error path or at stop()).
            if self._reader is not None:
                self._reader.stop(_READER_JOIN_TIMEOUT_S)
            # Don't double-wrap the explicit CommandError raised inside
            # the try (e.g. the START-rejection guard above). Re-raise it
            # as-is so callers see "Streaming START rejected by device:
            # ..." instead of "Failed to start streaming: Streaming
            # START rejected by device: ...". For any other exception,
            # wrap with `from e` to preserve the original traceback.
            # (Qodo PR #6 pass 3 #1.)
            if isinstance(e, CommandError):
                raise
            raise CommandError(f"Failed to start streaming: {e}") from e

    def _send_start(self, start_cmd: str) -> str:
        """Send START and hand everything that arrives with it to the stream.

        ``send_command`` would read and discard those bytes: the CSV/JSON
        metadata header (tick rate, column-to-channel mapping) and the first
        protobuf frames. Only a leading echo of the command and the prompt
        are dropped; the rest seeds the decode buffers. Returns the first
        text line, for the START-rejection check.
        """
        port = self._comm._serial
        port.write((start_cmd + "\r").encode("ascii"))
        # #263: bounded, no flush(). A stall raises SerialTimeoutException,
        # which start() reports as "Failed to start streaming".
        drain_output_bounded(
            port, getattr(self._comm, "send_drain_timeout", SEND_DRAIN_TIMEOUT_S))
        time.sleep(0.2)
        # As send_command: wait up to its timeout for the first bytes (a
        # rejection can arrive after the 200 ms settle), then read until the
        # line goes quiet. These bytes are the stream's first (a busy
        # stream keeps this loop reading for the whole timeout), so they
        # are read with read_backlog (#326, pc#328 r4): on Windows one large
        # read, where the line is quiet when a whole read timeout passes
        # with nothing; elsewhere what is waiting, as before.
        raw = bytearray()
        timeout = getattr(self._comm, "timeout", 0.3)
        if not isinstance(timeout, (int, float)):
            timeout = 0.3
        blocking = uses_blocking_read(port)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            data = read_backlog(port)
            if data:
                raw.extend(data)
                if blocking:
                    continue     # the next read waits for more, or is quiet
                time.sleep(0.05)
                if not port.in_waiting:
                    break
            elif blocking and raw:
                break
            elif not blocking:
                time.sleep(0.01)
        # If the read window ended inside the echo or the prompt (b"DAQIFI>"
        # with its space still in flight), read on briefly: deciding on a
        # partial console prefix would leave its tail in the stream.
        echo_line = start_cmd.encode("ascii") + b"\r\n"
        extra_deadline = time.monotonic() + 0.5
        while time.monotonic() < extra_deadline and self._ends_inside_console_prefix(
            bytes(raw), echo_line
        ):
            data = read_backlog(port)
            if data:
                raw.extend(data)
            elif not blocking:
                time.sleep(0.01)
        head = self._strip_console_prefix(bytes(raw), echo_line)
        if self._format == 0:
            self._pb_buffer.extend(head)
        else:
            self._read_buffer += head.decode("utf-8", errors="ignore")
        # For the rejection check: the first line with content, past blank
        # lines and a prompt on a line of its own.
        for line in head.decode("ascii", errors="ignore").splitlines():
            line = line.strip()
            if line.upper().startswith("DAQIFI>"):
                line = line[len("DAQIFI>"):].strip()
            if line and line != start_cmd:  # an echo the strip didn't reach
                return line
        return ""

    @staticmethod
    def _strip_prompt(data: bytes) -> bytes:
        """``data`` without one leading prompt. The firmware prompt is
        exactly "DAQIFI> " (microrl _PROMPT_DEFAULT, no line ending); a
        prompt on a line of its own loses its CR LF with it, as a unit:
        never a bare CR or LF, which can be a protobuf frame's length byte."""
        for prompt in _CONSOLE_PROMPTS:
            if data.startswith(prompt):
                return data[len(prompt):]
        return data

    @staticmethod
    def _is_console_noise(data: bytes) -> bool:
        """True if ``data`` is only line endings and prompts."""
        rest = data.replace(b"DAQIFI> ", b"").replace(b"DAQIFI>", b"")
        return not rest.strip(b"\r\n")

    @classmethod
    def _find_echo(cls, data: bytes, echo_line: bytes) -> int:
        """Where the START echo starts, if only line endings and prompts
        come before it; else -1."""
        position = data.find(echo_line)
        if position >= 0 and cls._is_console_noise(data[:position]):
            return position
        return -1

    @classmethod
    def _strip_console_prefix(cls, data: bytes, echo_line: bytes) -> bytes:
        """Drop the console output that can lead the START reply.

        When the echo of START is there, everything before it may be only
        line endings and prompts (a prompt pending from the previous command,
        blank lines), and that goes with the echo, as does one prompt after
        it. The console (microrl) ends the echo with exactly CR LF (ENDL,
        _ENDL_CRLF). Without an echo, line endings go only together with a
        prompt after them, which confirms they are console output: bare CR
        or LF bytes can be a protobuf frame's length byte."""
        position = cls._find_echo(data, echo_line)
        if position >= 0:
            # After the echo, the same rule: line endings go only together
            # with the prompt after them.
            rest = data[position + len(echo_line):]
            return rest[cls._console_prefix_end(rest):]
        return data[cls._console_prefix_end(data):]

    @classmethod
    def _console_prefix_end(cls, data: bytes) -> int:
        """End of the longest leading run of line endings and prompts that
        ends with a complete prompt; 0 if there is none."""
        end = 0
        position = data.find(b"DAQIFI>")
        while 0 <= position < 256:
            for prompt in _CONSOLE_PROMPTS:  # longest forms first
                if data.startswith(prompt, position):
                    candidate = position + len(prompt)
                    if cls._is_console_noise(data[:candidate]):
                        end = candidate
                    break
            position = data.find(b"DAQIFI>", position + 1)
        return end

    @classmethod
    def _ends_inside_console_prefix(cls, data: bytes, echo_line: bytes) -> bool:
        """True if ``data`` stops part-way through the console output that
        may lead the START reply: in the echo, in a prompt, or with only
        line endings and prompts so far (the echo may follow)."""
        position = cls._find_echo(data, echo_line)
        if position >= 0:
            rest = data[position + len(echo_line):]
            # Nothing after the echo yet, only line endings so far, or a
            # prompt still arriving ("DAQIFI> ", or a prompt line split after
            # its CR). The console prints a prompt after the command, so wait
            # for it rather than let it reach the decoder.
            if not rest or (cls._is_console_noise(rest) and not cls._console_prefix_end(rest)):
                return True
            return cls._ends_in_partial_console(rest)
        if data and cls._is_console_noise(data):
            return True
        return cls._ends_in_partial_console(data, echo_line)

    @classmethod
    def _ends_in_partial_console(cls, data: bytes, echo_line: bytes = b"") -> bool:
        """True if ``data`` is line endings and prompts followed by the
        start of a prompt (or of ``echo_line``) still arriving. A partial
        can only be the last few bytes."""
        candidates = [prompt for prompt in _CONSOLE_PROMPTS] + ([echo_line] if echo_line else [])
        longest = max(len(candidate) for candidate in candidates)
        for split in range(max(0, len(data) - longest), len(data)):
            head, tail = data[:split], data[split:]
            if any(candidate.startswith(tail) for candidate in candidates) and cls._is_console_noise(head):
                return True
        return False

    def stop(self, drain_timeout: Optional[float] = None):
        """
        Stop streaming.

        With a callback, the port reader goes on reading for 20 ms
        (``_STOP_SETTLE_S``, never longer than ``drain_timeout``), so the
        records that reached the PC within 20 ms of the call are delivered
        too; nothing is promised for records still on the board then. The
        reader then ends and STOP is sent; the callback keeps receiving
        samples meanwhile, and once STOP is answered it receives the whole
        records that had reached the host for the rest of ``drain_timeout``.
        **The callback can therefore still be called for up to
        ``drain_timeout`` seconds plus STOP's round trip after stop() is
        called** (on the streaming thread, while stop() waits). That round
        trip measured 150 to 400 ms on one PC with one Nyquist board; what
        bounds it is the command's own wait: at most the write's
        ``send_drain_timeout`` (5 s), then 0.1 s, then the connection's
        read ``timeout`` (1 s by default) for the reply. What is left after that is discarded, counted in
        :attr:`stop_discarded_bytes` and :attr:`stop_discarded_records`, and
        logged once as a WARNING. No callback starts after stop() returns.
        A stop() called from inside the callback delivers nothing more
        (what was buffered is counted).

        Args:
            drain_timeout: Seconds the callback may spend on what had
                arrived, default 5 (``_STOP_DRAIN_DEFAULT_S``); the
                reader's 20 ms count within it, STOP's round trip does not.
                0 delivers nothing more and reads no more. stop() waits up to this plus 2 s for the
                callback worker. Ignored without a callback.

        Raises:
            ValueError: If ``drain_timeout`` is not a finite number >= 0, or
                is too long to wait for (above ``threading.TIMEOUT_MAX`` less
                ``_STOP_JOIN_TIMEOUT_S``). Refused before STOP is sent.

        Example:
            stream.start(callback=on_sample)
            time.sleep(10)
            stream.stop()                    # up to 5 s for the backlog
            stream.stop(drain_timeout=0)     # or: discard it at once
        """
        if drain_timeout is None:
            drain_timeout = _STOP_DRAIN_DEFAULT_S
        if (isinstance(drain_timeout, bool)
                or not isinstance(drain_timeout, (int, float))
                or not drain_timeout >= 0 or math.isinf(drain_timeout)):
            raise ValueError(
                f"drain_timeout must be a finite number of seconds >= 0, "
                f"got {drain_timeout!r}")
        # The wait for the worker is drain_timeout plus _STOP_JOIN_TIMEOUT_S,
        # and a wait longer than threading.TIMEOUT_MAX raises. Refused here,
        # before anything is sent or changed (pc#328 r4).
        if drain_timeout > threading.TIMEOUT_MAX - _STOP_JOIN_TIMEOUT_S:
            raise ValueError(
                f"drain_timeout must be at most "
                f"{threading.TIMEOUT_MAX - _STOP_JOIN_TIMEOUT_S:g} s, "
                f"got {drain_timeout!r}")
        # The device may be recording to the SD card, which changes what is
        # on it, so a cached listing length is stale. Fired before the state
        # check below, so a redundant call still invalidates.
        if self._on_recording_change is not None:
            self._on_recording_change()
        if self._state != StreamState.RUNNING and not self._device_streaming:
            return

        # The order (pc#328): (1) the port reader ends, so from here only
        # this thread reads the port; (2) STOP goes out at once, so the
        # board is not left streaming into nobody's read, which would fill
        # its pool and count drops after the user's stop; (3) the worker
        # then delivers what was read (host memory only) and ends. A stop()
        # from the callback (this is the worker) asks for no drain: that
        # caller stopped after the sample in hand, and gets no more.
        timing = {"called": time.perf_counter()}
        self._stop_timing = timing
        session = self._stop_event
        thread = self._thread
        reader = self._reader
        session.drain = thread is None or thread is not threading.current_thread()
        # With a drain, the reader goes on reading for _STOP_SETTLE_S (at
        # most drain_timeout): what reached the PC by then is delivered,
        # wherever this call landed between two reads. That time counts
        # within drain_timeout: the drain after STOP gets the rest.
        settle_s = (min(_STOP_SETTLE_S, float(drain_timeout))
                    if session.drain and reader is not None else 0.0)
        session.drain_timeout = float(drain_timeout)
        session.settle_s = settle_s
        if reader is not None:
            reader.stop(_READER_JOIN_TIMEOUT_S, settle_s)
            timing["reader_joined"] = time.perf_counter()
            timing["reader_last_read"] = reader.last_read_end
            if reader.is_alive():
                _LOGGER.warning("The stream's port reader did not end within "
                                "%.1f s", _READER_JOIN_TIMEOUT_S + settle_s)
            elif reader.error is not None:
                # The worker may never ask for it now (it drains, and only
                # an idle worker raises a reader error): say it here.
                _LOGGER.warning("The stream's port failed while stop() was "
                                "reading the last records: %r", reader.error)

        stop_error: Optional[Exception] = None
        try:
            try:
                # Send SCPI command to stop streaming
                timing["stop_sent"] = time.perf_counter()
                self._comm.send_command(scpi.Streaming.STOP)
                timing["stop_replied"] = time.perf_counter()
                self._device_streaming = False
                self._state = StreamState.STOPPED
            except Exception as e:
                self._state = StreamState.ERROR
                stop_error = e
        finally:
            # Always, even when STOP's round trip is interrupted (pc#328 r4):
            # the port reader has already ended, so a worker left unsignalled
            # would poll an unread port. It now delivers what was read and
            # ends; the board may still be streaming, and a second stop()
            # sends STOP again.
            session.set()
        # Wait for the worker, unless this is the worker (stop() called
        # from the callback): it ends once the callback returns. A worker
        # still alive after the join keeps its reference, so start() can
        # refuse to run a second one beside it.
        if thread is not None and thread is not threading.current_thread():
            # The drain plus time for the callback in hand to return: the
            # join must not cut the drain short.
            join_s = _STOP_JOIN_TIMEOUT_S + (
                session.drain_timeout if session.drain else 0.0)
            try:
                thread.join(timeout=join_s)
            except RuntimeError:
                # Not started, or still bootstrapping after an interrupted
                # start(): nothing to wait for, and it won't read (its
                # session's event is set).
                pass
        # From here no callback starts, even from a worker the join gave up
        # on (it may still be inside a slow callback).
        session.returned.set()
        timing["worker_joined"] = time.perf_counter()
        if thread is not None and not thread.is_alive():
            self._thread = None

        if stop_error is not None:
            # Mirror the start() handler: don't double-wrap CommandError,
            # and preserve the traceback via `from e` for other types.
            if isinstance(stop_error, CommandError):
                raise stop_error
            raise CommandError(
                f"Failed to stop streaming: {stop_error}") from stop_error

    def read(self, num_samples: int = 1, timeout: Optional[float] = None) -> List[Sample]:
        """
        Read samples from stream (blocking).

        Args:
            num_samples: Number of samples to read
            timeout: Total seconds to wait for all ``num_samples``. None
                (the default) allows twice their duration at the configured
                sample rate, plus one second.

        Returns:
            List of samples

        Raises:
            RuntimeError: If not streaming
            TimeoutError: If ``num_samples`` didn't arrive within ``timeout``

        Example:
            stream.start()
            samples = stream.read(num_samples=100)
            for sample in samples:
                print(sample)
        """
        if self._state != StreamState.RUNNING:
            raise RuntimeError("Not streaming")

        if timeout is None:
            timeout = 2.0 * num_samples / max(self._sample_rate, 1) + 1.0
        samples = []
        deadline = time.monotonic() + timeout

        while len(samples) < num_samples:
            if time.monotonic() > deadline:
                raise TimeoutError(
                    f"Timeout reading {num_samples} samples: {len(samples)} "
                    f"arrived in {timeout:.3g} s"
                )

            # Try to read sample
            sample = self._poll_sample()
            if sample is _SKIPPED:
                continue
            if sample is not None:
                samples.append(sample)
                self._buffer.add_sample(sample)
                # Per-channel dispatch must fire from blocking reads too
                # — silently skipping it left polling-mode callers' channel
                # handlers stuck on stale samples (Qodo PR #142 pass 3 #1).
                self._dispatch_per_channel(sample)
            else:
                # Back off only when idle: a delay after every sample made
                # the reader fall behind a board at its configured rate
                # (#192).
                time.sleep(_IDLE_POLL_SECONDS)

        return samples

    def read_all(self, duration: float) -> SampleBuffer:
        """
        Read every sample that arrives during ``duration`` seconds.

        Returns after ``duration`` seconds whether or not the device sent
        anything (a stalled stream gives an empty buffer, never a hang).

        Args:
            duration: Duration in seconds

        Returns:
            SampleBuffer with the samples read in that time (only those)

        Example:
            stream.start()
            buffer = stream.read_all(duration=10.0)
            buffer.to_csv("data.csv")
        """
        if self._state != StreamState.RUNNING:
            raise RuntimeError("Not streaming")
        collected = SampleBuffer(sample_rate=self._sample_rate)
        deadline = time.monotonic() + duration
        while time.monotonic() < deadline:
            sample = self._poll_sample()
            if sample is _SKIPPED:
                continue
            if sample is not None:
                collected.add_sample(sample)
                self._buffer.add_sample(sample)
                self._dispatch_per_channel(sample)
            else:
                time.sleep(0.001)
        # Channels as known now: a CSV stream names its channels in a header
        # that arrives with the data. Without any, those the samples carry.
        collected.channels = list(self._channels) or sorted(
            {ch for sample in collected for ch in sample.channels}
        )
        return collected

    def _poll_sample(self) -> Any:
        """One poll of the stream: a :class:`Sample`; ``_SKIPPED`` when a
        complete record was taken but gave no sample (metadata, a
        digital-only or malformed record); or None when nothing was there.

        Callers wait only on None: a skipped record means more may be
        queued right behind it.
        """
        self._consumed_record = False
        sample = self._read_sample()
        if sample is None and self._consumed_record:
            return _SKIPPED
        return sample

    def _port_bytes(self):
        """-> (gap, data): new stream bytes for a parser. In callback mode
        from the port reader's queue (the parser never reads the port);
        otherwise from the port, unless the worker is draining."""
        reader = self._reader
        if reader is not None:
            return reader.take()
        if self._drain_only:
            return False, b""
        return False, read_backlog(self._comm._serial)  # see serial_read

    def _port_text(self) -> str:
        """New bytes for a text parser, decoded. After a host-queue gap the
        open partial record is discarded and parsing resumes after the next
        line end: the two halves of a cut record are never joined into one
        plausible, wrong record (pc#328). The parsers take only when no
        whole record is buffered, so the discarded text is a partial one."""
        gap, data = self._port_bytes()
        if gap:
            self._read_buffer = ""
            self._text_resync = True
        if self._text_resync and data:
            line_end = data.find(b"\n")
            if line_end < 0:
                return ""
            data = data[line_end + 1:]
            self._text_resync = False
        return data.decode('utf-8', errors='ignore')

    def _read_sample(self) -> Optional[Sample]:
        """
        Read a single sample from device.

        Dispatches to format-specific parser based on self._format.

        Returns:
            Sample, or None if none came of this read (a parser that took a
            record without producing a sample sets ``_consumed_record``)
        """
        if self._format == 0:
            return self._read_sample_protobuf()
        elif self._format == 1:
            return self._read_sample_json()
        elif self._format == 2:
            return self._read_sample_csv()
        else:
            raise ValueError(f"Unknown streaming format: {self._format}")

    def _read_sample_json(self) -> Optional[Sample]:
        """
        Parse JSON streaming data from the device.

        JSON format from firmware (new):
        {"meta":{"dev":"Nyquist NQ1","sn":"0123...","tick_hz":1000000}}
        {"ts":12345,"ai":[{"ch":0,"val":5000},{"ch":1,"val":3300}]}

        Field names:
        - ts: timestamp (device ticks)
        - ai: analog input array
        - di: digital input array
        - val: value (millivolts for ADC)
        - meta: metadata header (first message only)

        Returns:
            Sample or None if no data available
        """
        import json

        try:
            # Read from the port only when no whole record is buffered
            # (#326): on Windows read_backlog waits up to the port's read
            # timeout, and this returns one record per call, so reading on
            # every call would pace the stream at one record per timeout.
            bounds = _json_object_bounds(self._read_buffer)
            if bounds is None:
                # Not `+= self._port_text()`: that reads the buffer before
                # the call, which may clear it after a gap.
                text = self._port_text()
                self._read_buffer += text
                bounds = _json_object_bounds(self._read_buffer)
            if bounds is None:
                # No '{' yet, or an incomplete object: keep buffering
                return None
            start_idx, end_idx = bounds

            # Extract and parse JSON
            json_str = self._read_buffer[start_idx:end_idx]
            self._read_buffer = self._read_buffer[end_idx:]  # Remove parsed data
            self._consumed_record = True

            _LOGGER.debug("JSON data received: %s", json_str)

            data = json.loads(json_str)

            # Skip metadata header (first message of session)
            if 'meta' in data:
                # Extract and store tick rate for future timestamp conversion
                if 'tick_hz' in data['meta']:
                    self._tick_rate_hz = data['meta']['tick_hz']
                    _LOGGER.debug("Metadata received: %s", data['meta'])
                return None  # Not a sample, skip

            # Parse ADC data (new field name: 'ai' not 'adc'). Values follow
            # the firmware's rule (JSON_Encoder.c): volts written with
            # decimals by default, integers only at precision 0 (millivolts)
            # or in raw mode (codes); see integer_units.
            channels_data = {}
            units = None
            if 'ai' in data:
                ch_ids = [ch_data['ch'] for ch_data in data['ai']]
                read = self._read_values([ch_data['val'] for ch_data in data['ai']], json_str)
                if read is None:
                    return None  # mixes decimals and integers: not firmware output
                values, units = read
                channels_data = dict(zip(ch_ids, values))

            if not channels_data:
                # A digital-only record ({"ts":..,"di":[..]}: the firmware
                # sends one per DIO read when DIO streaming is on) has no
                # analog value; it isn't an analog sample, and must not
                # become a fake 0 V one.
                return None

            # Get timestamp from firmware (new field: 'ts' not 'timestamp')
            if 'ts' in data and self._tick_rate_hz:
                # Convert device ticks to seconds using tick rate from metadata
                timestamp = self._unwrap_tick(data['ts']) / self._tick_rate_hz
            else:
                # Fallback to current time if no tick rate available yet
                timestamp = time.time()

            # Create sample
            sample = Sample(
                timestamp=timestamp,
                channels=channels_data,
                units=units,
            )
            return sample

        except json.JSONDecodeError:
            # The malformed object was already cut from the buffer; the
            # complete objects behind it are still good.
            _LOGGER.warning("Skipping a malformed JSON record")
            return None
        except Warning:
            raise  # a promoted warning isn't a malformed record
        except Exception as e:
            _LOGGER.warning("Error reading sample: %s", e)
            return None

    def _read_values(self, raw, record: str):
        """The value reader's result for ``raw``. Its once-per-session
        warning, promoted to an error (``simplefilter('error')``), reaches
        the caller with ``record`` put back, so the next read returns it."""
        try:
            return self._value_reader.read(raw)
        except Warning:
            self._read_buffer = record + self._read_buffer
            raise

    def _read_sample_csv(self) -> Optional[Sample]:
        """
        Parse CSV streaming data from the device.

        CSV format from firmware (new with metadata header):
        # Device: Nyquist NQ1
        # Serial Number: 0123456789ABCDEF
        # Timestamp Tick Rate: 1000000 Hz
        ain0_ts,ain0_val,ain4_ts,ain4_val,ain7_ts,ain7_val,dio_ts,dio_val
        798519461,2773,798519465,2801,798519469,2795,798520000,15

        Only enabled channels are output. Values are in millivolts.

        Returns:
            Sample or None if no data available
        """
        try:
            # Read from the port only when no whole line is buffered (#326;
            # see _read_sample_json for why).
            if '\n' not in self._read_buffer:
                text = self._port_text()    # see _read_sample_json
                self._read_buffer += text

            # Look for complete line (ends with \n)
            newline_idx = self._read_buffer.find('\n')
            if newline_idx == -1:
                return None  # Incomplete line, keep buffering

            # Extract line
            line = self._read_buffer[:newline_idx].strip()
            self._read_buffer = self._read_buffer[newline_idx + 1:]  # Remove parsed data
            self._consumed_record = True

            if not line:
                return None  # Empty line

            # Skip metadata header lines (# Device, # Serial Number, # Timestamp Tick Rate)
            if line.startswith('#'):
                # Parse tick rate from metadata header
                if "Timestamp Tick Rate:" in line:
                    try:
                        # Format: "# Timestamp Tick Rate: 1000000 Hz"
                        parts = line.split(':')
                        if len(parts) > 1:
                            tick_str = parts[1].strip().replace(' Hz', '')
                            self._tick_rate_hz = int(tick_str)
                            _LOGGER.debug("CSV metadata: tick rate %s Hz", self._tick_rate_hz)
                    except ValueError:
                        pass
                return None  # Skip header lines

            # Detect and parse column header line (ain0_ts,ain0_val,... or ch0_ts,ch0_val,...)
            if '_ts' in line and '_val' in line:
                # Extract channel numbers from column headers
                import re
                # Match both ain{N}_ts and ch{N}_ts patterns
                ch_pattern = re.findall(r'(?:ain|ch)(\d+)_ts', line)
                if ch_pattern:
                    self._channels = [int(ch) for ch in ch_pattern]
                    # Keep the buffer's channel list in step: exports
                    # (to_dict/to_csv/to_dataframe) read it.
                    self._buffer.channels = list(self._channels)
                    _LOGGER.debug("CSV column headers: enabled channels %s", self._channels)
                return None

            _LOGGER.debug("CSV data received: %s", line)

            # Parse CSV values
            values = line.split(',')
            if len(values) < 1:
                return None

            # Parse channel data (timestamp,value pairs for enabled channels
            # only). A value is kept as written: an integer (millivolts at
            # precision 0, or a raw code) or a decimal (volts, the firmware's
            # default); the firmware rule below decides (csv_encoder.c).
            ch_ids = []
            raw_values = []
            i = 0  # Start from first field
            channel_idx = 0
            first_timestamp = None

            while i + 1 < len(values) and channel_idx < len(self._channels):
                try:
                    if values[i] and values[i+1]:  # Both timestamp and value present
                        ch_ts = int(values[i])  # Channel timestamp
                        ch_val = _csv_value(values[i + 1])

                        # Save first valid timestamp for sample
                        if first_timestamp is None:
                            first_timestamp = ch_ts

                        # Map to actual channel ID from enabled list
                        ch_ids.append(self._channels[channel_idx])
                        raw_values.append(ch_val)

                    channel_idx += 1
                    i += 2  # Move to next channel pair
                except (ValueError, IndexError):
                    break

            channels_data = {}
            units = None
            if raw_values:
                read = self._read_values(raw_values, line + '\n')
                if read is None:
                    return None  # mixes decimals and integers: not firmware output
                values_v, units = read
                channels_data = dict(zip(ch_ids, values_v))

            # Use device timestamp (convert using tick rate from metadata)
            if first_timestamp is not None and self._tick_rate_hz:
                timestamp = self._unwrap_tick(first_timestamp) / self._tick_rate_hz
            elif first_timestamp is not None:
                # Fallback to 1MHz if tick rate not available
                timestamp = self._unwrap_tick(first_timestamp) / 1_000_000.0
            else:
                timestamp = time.time()  # Fallback to PC time if no valid channels

            # Create sample
            if channels_data:
                sample = Sample(
                    timestamp=timestamp,
                    channels=channels_data,
                    units=units,
                )
                return sample
            else:
                return None

        except Warning:
            raise  # a promoted warning isn't a malformed record
        except Exception as e:
            _LOGGER.warning("Error parsing CSV sample: %s", e)
            return None

    def _read_sample_protobuf(self) -> Optional[Sample]:
        """Decode one streaming sample from the protobuf byte stream.

        Reads any available bytes, feeds them to a
        :class:`ProtobufMessageParser` (length-prefixed
        ``DaqifiOutMessage`` frames), and returns one :class:`Sample`
        per call. When a single frame produces multiple samples
        (e.g. firmware batched several ticks), the surplus is queued
        in ``self._pending_pb_samples`` and returned on subsequent
        calls.

        Returns ``None`` if no complete frame is buffered yet — the
        caller (``read()`` / ``_streaming_thread``) re-invokes after
        the next read window.

        Closes #148. The previous implementation hex-dumped the
        first 32 bytes and returned a hardcoded
        ``Sample(channels={0: 0.0})`` placeholder, so every PB
        consumer received the same fake value regardless of the
        actual ADC reading.
        """
        if self._pending_pb_samples:
            return self._pending_pb_samples.popleft()

        # Wrap the entire read+parse pipeline so any transport hiccup
        # (in_waiting probe, serial.read I/O error) or parser failure
        # surfaces as a CommandError. Without this, blocking read()
        # callers would see raw pyserial / protobuf exceptions and
        # the callback thread's generic "Streaming error" message
        # would mask the actual fault site (Qodo PR #149
        # /agentic_review #3).
        try:
            gap, data = self._port_bytes()
            if gap:
                # Length-prefixed frames carry no sync mark, so after a cut
                # there is no reliable way to find the next frame: end the
                # stream rather than guess (pc#328).
                self._pb_buffer.clear()
                raise CommandError(
                    "Protobuf stream data was dropped at the host (the "
                    "callback fell behind and the stream's host queue was "
                    "full); its frames cannot be resynchronised reliably, so "
                    "the stream was ended")
            if data:
                self._pb_buffer.extend(data)

            if not self._pb_buffer:
                return None

            if self._pb_parser is None:
                # Lazy import keeps the protobuf generated module out
                # of the CSV/JSON hot path. The factory mirrors
                # ``DaqifiStreamingDevice._default_message_factory``
                # so both paths decode identically.
                from ._internal.proto.DaqifiOutMessage_pb2 import (
                    DaqifiOutMessage,
                )
                self._pb_parser = ProtobufMessageParser(
                    message_factory=lambda payload: DaqifiOutMessage.FromString(
                        bytes(payload)
                    )
                )

            # Pass the bytearray directly — the parser uses index
            # and slice operations both of which work on bytearray
            # without conversion. Wrapping with bytes(...) here
            # would re-copy the entire buffer on every parse, exactly
            # the O(n) cost the bytearray switch was meant to avoid.
            # (Qodo PR #149 /agentic_review pass 3 #3.)
            messages, consumed = self._pb_parser.parse_messages(
                self._pb_buffer
            )
            if consumed:
                del self._pb_buffer[:consumed]
                self._consumed_record = True
            elif len(self._pb_buffer) > self._PB_BUFFER_HARD_CAP:
                # Parser made no forward progress and the buffer keeps
                # growing — the wire is desynced (firmware reboot mid-
                # stream, garbage from another device, transient line
                # corruption). Drop the oldest half and keep the tail:
                # any in-flight frame is much more likely to be near
                # the current write pointer than at the start of the
                # accumulated garbage. The parser's resync-on-
                # malformed logic (advance one byte at a time) will
                # recover from the kept tail.
                #
                # max(1, …) guards the monkeypatched-tiny-cap case
                # where _PB_BUFFER_HARD_CAP // 2 == 0 would make
                # del buf[:-0] a no-op and silently disable the
                # safety mechanism (Qodo PR #149 /agentic_review
                # pass 3 #6).
                half = max(1, self._PB_BUFFER_HARD_CAP // 2)
                del self._pb_buffer[:-half]

            for inbound in messages:
                for sample in self._samples_from_pb_message(inbound.data):
                    self._pending_pb_samples.append(sample)
        except CommandError:
            # Already in the right shape — don't double-wrap.
            raise
        except Exception as e:
            raise CommandError(f"Failed to read PB stream: {e}") from e

        if self._pending_pb_samples:
            return self._pending_pb_samples.popleft()
        return None

    def _unwrap_tick(self, raw_tick: int) -> int:
        """Place a raw 32-bit device tick on this session's unbroken scale.

        Each tick is placed by its signed 32-bit distance from the previous
        one, so a rollover continues upwards instead of jumping back to
        zero, and a slightly older tick (a sample queued earlier) steps back
        a little. The session's first tick keeps its raw value (#193).

        Limit: the counter only gives the step modulo 2^32, so a gap in the
        device's own samples longer than half a period (2^31 ticks: 42.9 s
        at 50 MHz, 51.1 s at 42 MHz) reads as a step back. A running stream
        doesn't produce one at any configured rate, and a new session starts
        afresh. Host time was tried as a second source, but pyserial gives
        no arrival time, and every way of estimating it misjudged ordinary
        pauses as whole periods.
        """
        raw = int(raw_tick) & _TICK_MASK
        if self._last_raw_tick is None:
            self._unwrapped_tick = raw
        else:
            delta = (raw - self._last_raw_tick) & _TICK_MASK
            if delta >= _TICK_HALF_RANGE:
                delta -= _TICK_RANGE
            self._unwrapped_tick += delta
        self._last_raw_tick = raw
        return self._unwrapped_tick

    def _samples_from_pb_message(self, message: Any) -> List["Sample"]:
        """Convert a parsed ``DaqifiOutMessage`` into one or more
        :class:`Sample` objects.

        - Prefers ``analog_in_data_float`` (USB firmware, pre-scaled
          to volts) over ``analog_in_data`` (WiFi firmware, raw ADC
          counts). The raw path is exposed unscaled — callers that
          need volts on WiFi should go through ``DaqifiStreamingDevice``
          which carries the calibration coefficients.
        - Maps payload positions to channel indices via
          ``self._channels`` (the channel list the caller started
          streaming with). ``self._channels[0]`` owns
          ``analog_in_data_float[0]``, etc.
        - Computes ``Sample.timestamp`` from ``msg_time_stamp /
          tick_rate_hz`` when the tick rate is known, falling back
          to ``time.time()`` otherwise. The CSV path establishes
          ``_tick_rate_hz`` from the header line; the protobuf
          stream has no equivalent header, so callers needing
          precise device-relative timestamps should set it
          out-of-band (typically via the device's status message).
        - Handles batched frames where ``len(analog_in_data_float)``
          is a multiple of ``len(self._channels)`` greater than one:
          each block of ``len(channels)`` values becomes its own
          ``Sample``, with per-sample timestamps from
          ``analog_in_data_ts`` when available.
        - A short frame (an enabled channel had no valid sample that
          tick) with an ``analog_in_data_mask`` that fits gives one
          ``Sample`` holding only the channels the mask names (#308).
          One it cannot place is dropped and counted in
          :attr:`short_frames_dropped`.
        """
        values = list(getattr(message, "analog_in_data_float", None) or [])
        if not values:
            values = [float(v) for v in (
                getattr(message, "analog_in_data", None) or []
            )]
        # A frame carries one value per channel ENABLED ON THE DEVICE, in
        # ascending channel order. Mapping by the caller's list instead
        # relabelled channel 1's data as channel 0 and doubled the apparent
        # rate whenever the two differed (#162). The caller's list then
        # selects which of those channels the sample keeps.
        source = self._device_channels or self._channels
        if not values or not source:
            return []
        wanted = set(self._channels) if self._channels else set(source)

        num_channels = len(source)
        per_sample_ts = list(getattr(message, "analog_in_data_ts", None) or [])
        msg_ts = getattr(message, "msg_time_stamp", 0)

        def _convert_ts(raw_ts: int) -> float:
            if self._tick_rate_hz and self._tick_rate_hz > 0:
                return self._unwrap_tick(raw_ts) / float(self._tick_rate_hz)
            return time.time()

        # A short frame (an enabled channel had no valid sample that tick)
        # says which enabled channels it holds, from firmware 3.10.0 (#308):
        # bit j is the j-th enabled channel, source[j]. The absent channels
        # are left out of the Sample (sample[ch] reads NaN), never filled.
        mask = int(getattr(message, "analog_in_data_mask", 0) or 0)
        if mask:
            if not mask_fits(mask, len(values), num_channels):
                self._drop_short_frame(len(values), num_channels, mask)
                return []
            channels = {
                source[position]: float(value)
                for position, value in zip(mask_positions(mask), values)
                if source[position] in wanted
            }
            raw_ts = msg_ts + (per_sample_ts[0] if per_sample_ts else 0)
            if not channels:
                return []
            return [Sample(timestamp=_convert_ts(raw_ts), channels=channels)]

        if len(values) % num_channels != 0:
            # A short frame with no mask: which channel is missing cannot be
            # told, so its values are not guessed at (read by position, they
            # would land on the wrong channels). Counted, and the first one
            # is logged, so the drop is never silent (#308).
            self._drop_short_frame(len(values), num_channels, 0)
            return []

        samples: List[Sample] = []
        batch_count = len(values) // num_channels
        for i in range(batch_count):
            block = values[i * num_channels : (i + 1) * num_channels]
            # analog_in_data_ts is an offset to msg_time_stamp
            # (DaqifiOutMessage.proto, field 4), not an absolute time.
            raw_ts = msg_ts + (per_sample_ts[i] if i < len(per_sample_ts) else 0)
            channels = {
                ch: float(block[idx])
                for idx, ch in enumerate(source)
                if ch in wanted
            }
            if channels:
                samples.append(Sample(timestamp=_convert_ts(raw_ts), channels=channels))
        return samples

    def _streaming_thread(self, stop_event: Optional[threading.Event] = None):
        """Background thread for callback-based streaming"""
        stop_event = stop_event if stop_event is not None else self._stop_event
        while not stop_event.is_set():
            try:
                sample = self._poll_sample()
                if sample is _SKIPPED:
                    continue
                if sample is not None:
                    self._deliver(sample)
                else:
                    reader = self._reader
                    if reader is not None:
                        reader.raise_if_failed()
                    # Wait only when there was nothing to deliver. Pacing
                    # every sample by the sample period, as before, could
                    # never keep up: reading a sample takes time too, so the
                    # backlog grew for the whole session (#192).
                    time.sleep(_IDLE_POLL_SECONDS)

            except Warning:
                # Promoted to an error, with no caller on this thread to
                # raise it to; the record was kept for the next read.
                _LOGGER.warning("Streaming warning", exc_info=True)
            except Exception:
                _LOGGER.exception("Streaming error")
                self._state = StreamState.ERROR
                reader = self._reader
                if reader is not None:
                    reader.stop(0)   # nobody parses any more; signal only
                return  # no drain either: no callback after an error
        if stop_event.is_set():
            self._drain_after_stop(stop_event)

    def _deliver(self, sample: Sample) -> None:
        """Hand one sample to the buffer, the per-channel handlers and the
        callback."""
        self._buffer.add_sample(sample)
        self._dispatch_per_channel(sample)
        if self._callback is not None:
            self._callback(sample)

    def _drain_after_stop(self, stop_event: threading.Event) -> None:
        """Deliver what had reached the host when stop() asked the worker
        to end, without reading the port again (pc#328): the port reader's
        queue, decoded protobuf samples, whole text records and whole
        protobuf frames. Bounded by the session's ``drain_timeout`` (0 when
        the callback itself called stop()) and by stop() returning. Whatever
        is left then is discarded: counted in ``stop_discarded_bytes`` /
        ``stop_discarded_records`` and logged once."""
        drain = getattr(stop_event, "drain", False)
        budget = getattr(stop_event, "drain_timeout", _STOP_DRAIN_DEFAULT_S)
        # The reader's settling time after the call counts within it.
        left = max(budget - getattr(stop_event, "settle_s", 0.0), 0.0)
        deadline = time.monotonic() + (left if drain else 0.0)
        returned = getattr(stop_event, "returned", None)
        delivered = 0
        why = None
        self._drain_only = True
        try:
            if not drain:
                why = "the callback called stop()"
            while why is None:
                if returned is not None and returned.is_set():
                    why = "stop() had returned"
                    break
                if time.monotonic() >= deadline:
                    why = ("drain_timeout was 0" if budget <= 0 else
                           "drain_timeout (%g s) ran out" % budget)
                    break
                sample = self._poll_sample()
                if sample is _SKIPPED:
                    continue
                if sample is None:
                    break  # every whole buffered record was delivered
                self._deliver(sample)
                delivered += 1
        except Exception:
            _LOGGER.exception("Streaming error while delivering the samples "
                              "buffered at stop()")
            why = "of that error"
        try:
            self._count_discarded(delivered, why)
        finally:
            self._drain_only = False

    def _count_discarded(self, delivered: int, why: Optional[str]) -> None:
        """Count, then drop, everything still buffered at the end of a
        session: bytes as they sit (the port reader's queue, the text and
        protobuf buffers), records by parsing them without delivering, for
        at most _DISCARD_COUNT_BUDGET_S. Logs once when anything is left."""
        reader = self._reader
        nbytes = ((reader.queued_bytes if reader is not None else 0)
                  # (a record's trailing line end is not data)
                  + len(self._read_buffer.strip().encode("utf-8", "ignore"))
                  + len(self._pb_buffer))
        pending = len(self._pending_pb_samples)
        if nbytes == 0 and pending == 0:
            return
        records: Optional[int] = 0
        deadline = time.monotonic() + _DISCARD_COUNT_BUDGET_S
        try:
            while True:
                if time.monotonic() >= deadline:
                    records = None
                    break
                sample = self._poll_sample()
                if sample is _SKIPPED:
                    continue
                if sample is None:
                    break
                records += 1
        except Exception:                             # noqa: BLE001
            records = None   # unparseable leftovers: the bytes still count
        while reader is not None and reader.queued_bytes:
            reader.take()                             # release the rest
        self._read_buffer = ""
        self._pb_buffer.clear()
        self._pending_pb_samples.clear()
        self._stop_discarded_bytes = nbytes
        self._stop_discarded_records = records
        if why is None:
            # Only a partial record was left (the drain delivered every
            # whole one): the rest of it never arrived. Not worth a warning.
            if not records:
                _LOGGER.debug("stop(): %d bytes of a partial record were "
                              "left", nbytes)
                return
            why = "of an unknown reason"
        _LOGGER.warning(
            "stop(): delivered %d buffered samples, then discarded %s "
            "samples (%d bytes) because %s; see "
            "StreamManager.stop_discarded_bytes / stop_discarded_records",
            delivered, "an unknown number of" if records is None else records,
            nbytes, why)

    def _dispatch_per_channel(self, sample: Sample) -> None:
        """Fan a multi-channel :class:`Sample` out to per-channel handlers
        when ``per_channel_dispatch`` is wired (closes #107).

        ``Sample.timestamp`` is device-relative seconds in the common
        decode paths (``ts / tick_hz``), not UNIX epoch seconds — feeding
        it to ``datetime.fromtimestamp`` directly produces 1970-era
        timestamps. We anchor against the first dispatched sample's
        timestamp to recover wall-clock time:

            epoch = epoch_at_first_dispatch + (sample.ts - sample.ts_at_first_dispatch)

        This is approach B from Qodo PR #142 pass 2 — keeps
        ``Sample.timestamp`` semantics unchanged and shifts the
        epoch-anchoring concern into the dispatch closure where the
        per-channel ``DataSample`` is actually constructed.

        A misbehaving handler must not poison the streaming thread or
        starve other channels — log and continue per channel.
        """
        if self._per_channel_dispatch is None:
            return
        # NaN/inf in sample.timestamp would poison _dispatch_last_sample_ts
        # because NaN comparisons (NaN < 0, NaN > 60) all evaluate False,
        # so the re-anchor guard never triggers; subsequent epoch_seconds
        # become NaN and never recover. Drop the sample without touching
        # any state — preserves the prior good anchor for the next valid
        # sample. (Qodo PR #142 pass 6 importance 9.)
        if not math.isfinite(sample.timestamp):
            return
        if self._dispatch_sample_base is None or self._dispatch_epoch_base is None:
            self._dispatch_sample_base = sample.timestamp
            self._dispatch_epoch_base = time.time()
            self._dispatch_last_sample_ts = sample.timestamp
        # Per-sample step (NOT cumulative delta). Re-anchor on
        # backwards or >60s jumps from the previous sample — those
        # signal device tick wrap, mid-stream reset, or parser
        # reseating after a recovery window. The earlier cumulative-
        # delta guard incorrectly fired ~every 60s on a healthy stream
        # (Qodo PR #142 pass 5 #4).
        step = sample.timestamp - self._dispatch_last_sample_ts
        if step < 0.0 or step > 60.0:
            self._dispatch_sample_base = sample.timestamp
            self._dispatch_epoch_base = time.time()
        epoch_seconds = self._dispatch_epoch_base + (
            sample.timestamp - self._dispatch_sample_base
        )
        self._dispatch_last_sample_ts = sample.timestamp
        for channel_index, value in sample.channels.items():
            try:
                self._per_channel_dispatch(channel_index, value, epoch_seconds)
            except Exception:
                import logging
                logging.getLogger(__name__).exception(
                    "per-channel dispatch raised on channel %d", channel_index
                )

    def __enter__(self):
        """Context manager entry"""
        self.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit. Leaving on an exception (KeyboardInterrupt
        included) discards the backlog at once instead of delivering it for
        up to 5 s; it is still counted and logged."""
        self.stop(drain_timeout=0 if exc_type is not None else None)

    def __repr__(self) -> str:
        return (f"StreamManager(channels={self._channels}, "
                f"rate={self._sample_rate}Hz, state={self._state.value})")


class AsyncStreamManager:
    """
    Async stream manager for non-blocking streaming.

    Provides async/await interface for streaming operations.
    Requires Python 3.7+ with asyncio.
    """

    def __init__(
        self,
        comm: SerialInterface,
        channels: List[int],
        sample_rate: int = 1000,
        format: int = 1,
        per_channel_dispatch: Optional[Callable[[int, float, float], None]] = None,
        buffer_size: Optional[int] = DEFAULT_BUFFER_SIZE,
        integer_units: Optional[str] = None,
        on_recording_change: Optional[Callable[[], None]] = None,
    ):
        """
        Initialize async stream manager.

        Args:
            comm: Serial communication interface
            channels: List of channel indices to stream
            sample_rate: Sample rate in Hz
            format: Streaming format - 0=ProtoBuf, 1=JSON (default), 2=CSV
            per_channel_dispatch: See :class:`StreamManager`. Forwarded
                to the wrapped synchronous manager.
            buffer_size: See :class:`StreamManager`.
            integer_units: See :class:`StreamManager`.
            on_recording_change: See :class:`StreamManager`.
        """
        self._stream = StreamManager(
            comm,
            channels,
            sample_rate,
            format,
            per_channel_dispatch=per_channel_dispatch,
            buffer_size=buffer_size,
            integer_units=integer_units,
            # Forwarded, not re-implemented: start()/stop() below delegate
            # to the wrapped manager, so the hook fires exactly once.
            on_recording_change=on_recording_change,
        )

    @property
    def short_frames_dropped(self) -> int:
        """The wrapped stream's :attr:`StreamManager.short_frames_dropped`:
        protobuf frames dropped this session because their channels cannot
        be told (#308)."""
        return self._stream.short_frames_dropped

    @property
    def dropped_bytes(self) -> int:
        """See :attr:`StreamManager.dropped_bytes`."""
        return self._stream.dropped_bytes

    @property
    def stop_discarded_bytes(self) -> int:
        """See :attr:`StreamManager.stop_discarded_bytes`."""
        return self._stream.stop_discarded_bytes

    @property
    def stop_discarded_records(self) -> Optional[int]:
        """See :attr:`StreamManager.stop_discarded_records`."""
        return self._stream.stop_discarded_records

    async def start(self):
        """Start streaming (async)"""
        import asyncio
        await asyncio.get_event_loop().run_in_executor(None, self._stream.start)

    async def stop(self, drain_timeout: Optional[float] = None):
        """Stop streaming (async); ``drain_timeout`` as in
        :meth:`StreamManager.stop`."""
        import asyncio
        import functools
        await asyncio.get_event_loop().run_in_executor(
            None, functools.partial(self._stream.stop, drain_timeout))

    async def read(self, num_samples: int = 1, timeout: Optional[float] = None) -> List[Sample]:
        """
        Read samples (async).

        Args:
            num_samples: Number of samples to read
            timeout: Total seconds for all of them; see
                :meth:`StreamManager.read`

        Returns:
            List of samples

        Example:
            async with AsyncStreamManager(comm, [0, 1], 1000) as stream:
                samples = await stream.read(100)
        """
        import asyncio
        import functools
        return await asyncio.get_event_loop().run_in_executor(
            None,
            functools.partial(self._stream.read, num_samples, timeout),
        )

    async def __aenter__(self):
        """Async context manager entry"""
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """Async context manager exit; on an exception the backlog is
        discarded at once, as in :meth:`StreamManager.__exit__`."""
        await self.stop(drain_timeout=0 if exc_type is not None else None)

    def __aiter__(self):
        """Async iterator"""
        return self

    async def __anext__(self) -> Sample:
        """
        Get next sample (async iterator).

        Example:
            async for sample in stream:
                print(sample)
        """
        import asyncio

        if self._stream.state != StreamState.RUNNING:
            raise StopAsyncIteration

        samples = await self.read(num_samples=1)
        if samples:
            return samples[0]
        raise StopAsyncIteration
