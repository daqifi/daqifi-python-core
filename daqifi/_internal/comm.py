"""
Internal serial communication layer for DAQiFi Nyquist devices.

This module provides low-level SCPI command interface over serial port.
Not intended for direct use - use the public API instead.
"""

import errno
import math
import re
import serial
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import IO, Any, Callable, Generic, List, Optional, Protocol, Sequence, Tuple, TypeVar, Union, runtime_checkable
from enum import IntEnum
import builtins

from .scpi import (ConnectionStatus, contains_scpi_error,
                   find_system_error_reply)


T = TypeVar("T")

#: Deadline for SerialInterface.close()'s output drain, in seconds (#259).
#:
#: ⛔ close() used to call serial.flush() with no bound at all, and
#: write_timeout does not govern flush(): pyserial 3.5 polls out_waiting with
#: no deadline on Windows and calls tcdrain() on POSIX, neither of which takes
#: a timeout. So a device that stopped draining hung disconnect() forever,
#: AFTER the session's work was finished and before the caller could report
#: its result.
#:
#: Generous on purpose. A real post-soak USB-CDC drain on this hardware has
#: measured over 5 s and under 20 s, so a short bound would report a LIVE
#: device as wedged — which is the failure this bound exists to avoid
#: creating, not one to trade for. Per-instance via
#: SerialInterface.close_drain_timeout.
CLOSE_DRAIN_TIMEOUT_S = 20.0

#: Deadline for open()'s echo-disable drain, in seconds (#262).
#:
#: open() used to call serial.flush() after writing ``SYSTem:ECHO -1``, the
#: same unbounded wait close() had (see CLOSE_DRAIN_TIMEOUT_S), and the
#: ``except SerialException`` around it could not help: a blocked tcdrain()
#: raises nothing, so connect() simply never returned.
#:
#: Sized for what open() writes, not for close()'s post-soak case: 16 bytes
#: into a freshly reset output buffer. That is ~1.4 ms on the wire at
#: 115200 baud and ~17 ms even at 9600, and a USB-CDC port hands it to the
#: host stack in one transfer. 1 s is a margin of 60x over the slowest of
#: those, while still turning a wedged adapter into a prompt connect failure
#: rather than a hang. Per-instance via SerialInterface.open_drain_timeout.
OPEN_DRAIN_TIMEOUT_S = 1.0

#: Deadline for the drain after a command write, in seconds (#263).
#:
#: send_command(), query_binary(), the SD file getters and streaming's START
#: wrote a command and then called serial.flush(), the same unbounded wait
#: close() (#259) and open() (#262) had: a port that stopped taking bytes
#: blocked the caller forever, with nothing raised. They now use the same
#: bounded poll, drain_output_bounded().
#:
#: A command is tens of bytes, which a USB-CDC port hands to the host stack
#: in one transfer and a 9600-baud UART sends in well under 0.1 s. 5 s is
#: generous for that while still turning a wedged port into an error the
#: caller sees, rather than a hang. Per-instance via
#: SerialInterface.send_drain_timeout.
SEND_DRAIN_TIMEOUT_S = 5.0


def parse_oper_condition(raw: Any, query: str = "STATus:OPERation:CONDition?"
                         ) -> Optional[int]:
    """The integer reply to STATus:OPERation:CONDition? in ``raw``, or None.

    #299: open() asks this before the echo is disabled, so the bytes can
    hold the echoed command and a prompt around the value. Only a WHOLE
    line that is a bare non-negative integer counts; with several, the last
    wins (the reply follows its echo). Pure."""
    value = None
    for line in _reply_parts(raw, query)[0]:
        if line.isascii() and line.isdigit():
            value = int(line)
    return value


#: A SCPI error reply in the negative-code form, ``-113`` or
#: ``-113,"Undefined header"``. The ``**ERROR``/``ERROR`` forms are the
#: ones scpi.contains_scpi_error recognises.
_SCPI_ERROR_LINE = re.compile(r'^-\d+(\s*,\s*".*")?$')
#: A SYSTem:ERRor? reply, ``0,"No error"`` or ``-113,"Undefined header"``.
_ERROR_QUEUE_LINE = re.compile(r'^[+-]?\d+\s*,')
#: A byte a SCPI reply never holds: anything but printable ASCII, tab, CR
#: and LF. Every firmware stream frame holds one (its first field tag,
#: 0x08: NanoPB_Encoder.c, the Nanopb_EncodeStreamingFast wire format).
_NON_TEXT_BYTE = re.compile(rb"[^\x09\x0a\x0d\x20-\x7e]")
_TEXT_BYTES = frozenset(range(0x20, 0x7f)) | {0x09, 0x0a, 0x0d}
#: The console prompt, in any case (firmware variants print ``DAQiFi>``
#: and ``daqifi>``; scpi.find_system_error_reply strips it the same way).
_PROMPT = "DAQIFI>"
#: The most unresolved bytes carried from one read to the next: one whole
#: frame (the parser's own cap) plus a reply line.
_CARRY_CAP = 4096 + 256


def _strip_prompt(line: str) -> str:
    """``line`` without blanks and without any leading prompt."""
    line = line.strip(" \t")
    while line.upper().startswith(_PROMPT):
        line = line[len(_PROMPT):].strip(" \t")
    return line


def _reply_parts(raw: Any, query: str):
    """(whole lines, tail) of plain text ``raw``: the lines a line break
    ended, with the echoed ``query`` and any prompt removed (empty ones
    dropped), and the unterminated rest. For parse_oper_condition, which
    reads a quiet port; a port a stream may pour into is read with
    _InBandReader. Pure."""
    if isinstance(raw, (bytes, bytearray)):
        raw = bytes(raw).decode("latin-1")
    text = (raw or "").replace(query, "\n")
    pieces = re.split(r"\r\n|\r|\n", text)
    lines = [p for p in (_strip_prompt(x) for x in pieces[:-1]) if p]
    return lines, _strip_prompt(pieces[-1])


def _is_error_line(line: str) -> bool:
    """A SCPI error reply in any form the library recognises (r3 #1)."""
    return contains_scpi_error([line]) or bool(_SCPI_ERROR_LINE.match(line))


def _is_int_line(line: str) -> bool:
    """A line that is only an integer: ASCII digits, nothing else (no
    comma, quote, brace, colon or bracket, so no CSV or JSON row)."""
    return line.isascii() and line.isdigit()


_FRAME_CODEC = None


def _frame_codec():
    """python-core's own framing primitives and the generated decoder,
    imported on first use: (read_length_prefix, plausible_tag, max_size,
    message_class, unknown_field_set)."""
    global _FRAME_CODEC
    if _FRAME_CODEC is None:
        from google.protobuf.unknown_fields import UnknownFieldSet
        from daqifi.communication import (_MAX_MESSAGE_SIZE_BYTES,
                                          _is_plausible_field_tag_byte,
                                          _try_read_length_prefix)
        from .proto.DaqifiOutMessage_pb2 import DaqifiOutMessage
        _FRAME_CODEC = (_try_read_length_prefix, _is_plausible_field_tag_byte,
                        _MAX_MESSAGE_SIZE_BYTES, DaqifiOutMessage,
                        UnknownFieldSet)
    return _FRAME_CODEC


def _decodes_as_frame(payload: bytes) -> bool:
    """True when ``payload`` is a whole DaqifiOutMessage stream frame.

    - It starts with tag 0x08 (field 1, msg_time_stamp, varint): every
      firmware stream frame does (NanoPB_Encoder.c, the
      Nanopb_EncodeStreamingFast wire format), and no text byte is 0x08.
    - The generated decoder accepts it.
    - No unknown entry carries a number the descriptor DEFINES. Protobuf
      files a wire type that does not match its field (``\\r`` is field 1
      as fixed32) as an unknown entry under that field's number: that is
      what text read as a frame looks like. An unknown entry with a number
      the descriptor does not define is a field this copy of the proto
      does not know yet (fw#1346's field 76, analog_in_data_mask, on a
      frame missing a sample), and the frame is still a frame: the
      decoder only accepts it if its wire format is well formed."""
    if not payload or payload[0] != 0x08:
        return False
    _, _, _, message, unknown = _frame_codec()
    try:
        msg = message.FromString(payload)
    except Exception:          # google.protobuf.message.DecodeError
        return False
    defined = message.DESCRIPTOR.fields_by_number
    return all(f.field_number not in defined for f in unknown(msg))


class _InBandReader:
    """Read a reply on a port a protobuf stream may be pouring into (#299
    r5, replacing the r3 digits-after-a-binary-byte rule).

    The firmware writes stream data and SCPI replies through the same
    all-or-nothing, mutex-guarded UsbCdc_WriteToBuffer, so a reply lands
    BETWEEN whole stream writes (V: UsbCdc.c, streaming.c). Each stream
    write is assumed to hold only whole length-delimited DaqifiOutMessage
    frames (I; checked on hardware by the test suite's #299 USB run).

    So the bytes are walked as frames: a varint length, then a payload
    that starts with tag 0x08 and that the generated decoder accepts with
    no wire-type mismatch on a defined field (see _decodes_as_frame),
    holding at least one byte that is not text. A complete frame is skipped. Where no frame
    validates, the byte is text. Text between two frames (or a buffer
    edge) is a RUN; a run holding any byte that is not text is DIRTY (a
    frame that did not validate, or the tail of one cut by the read) and
    none of its lines count. In a clean run, a line counts only when it is
    WHOLE: it starts at a frame end, a line break or a synced buffer start,
    and a line break ends it. The echoed query and any prompt are removed.
    A trailing partial frame or partial line is never a line.

    ``feed`` as bytes arrive, ``answered`` to ask whether a whole line can
    answer yet, ``finish`` when the read is over. ``carry`` gives the
    unresolved bytes (a frame or line the read cut) for the next read.
    """

    def __init__(self, query: str, synced: bool = True, dirty: bool = False,
                 errq: bool = False):
        self.query = query
        self._errq = errq
        self._buf = bytearray()
        self._pos = 0
        self._line = bytearray()
        self._line_whole = synced
        self._run_dirty = dirty
        self._run_lines: List[str] = []
        self._run_answers = False
        self._boundary = 0
        self._boundary_state = (synced, dirty)     # before any boundary
        self._finished = False
        self._has_answer = False
        self._answer_shape = False   # an answering line, even in a dirty run
        self._fresh: List[str] = []  # see fresh_lines
        self.lines: List[str] = []        # whole lines of clean runs
        self.frames = 0
        self.foreign = False
        self.tail = ""

    # -- walking ------------------------------------------------------------
    def feed(self, data: bytes) -> "_InBandReader":
        self._buf += data
        self._walk(final=False)
        return self

    def finish(self) -> "_InBandReader":
        if not self._finished:
            self._walk(final=True)
            self._end_run(final=True)
            self._finished = True
        return self

    def _frame_at(self, i: int, final: bool):
        """('frame', end), ('text', 0), ('wait', 0) or ('partial', 0)."""
        read_prefix, plausible, max_size, _, _ = _frame_codec()
        buf = self._buf
        n = len(buf)
        length, k, malformed = read_prefix(bytes(buf[i:i + 5]))
        if malformed:
            return "text", 0
        if length is None:                       # the varint is cut
            return ("wait", 0) if not final else (self._final_rule(i), 0)
        if length < 1 or length > max_size:
            return "text", 0
        start = i + k
        end = start + length
        if start < n and not plausible(buf[start]):
            return "text", 0
        if end > n:
            return ("wait", 0) if not final else (self._final_rule(i), 0)
        if not _NON_TEXT_BYTE.search(buf, i, end):
            return "text", 0                     # all text: a reply, not a frame
        if _decodes_as_frame(bytes(buf[start:end])):
            return "frame", end
        return "text", 0

    def _final_rule(self, i: int) -> str:
        """At the end of the read, a frame claimed at ``i`` cannot complete.
        Text when the bytes from ``i`` are text up to a line break (a reply
        whose digit reads as a frame length) or to the end; otherwise the
        rest is a trailing partial frame."""
        m = _NON_TEXT_BYTE.search(self._buf, i)
        if m is None:
            return "text"
        seg = self._buf[i:m.start()]
        return "text" if (b"\n" in seg or b"\r" in seg) else "partial"

    def _walk(self, final: bool) -> None:
        buf = self._buf
        i = self._pos
        n = len(buf)
        while i < n:
            kind, end = self._frame_at(i, final)
            if kind == "wait":
                break
            if kind == "frame":
                self._end_run(final=False)
                self.frames += 1
                self.foreign = True
                i = end
                self._mark_boundary(i)
                continue
            if kind == "partial":
                self.foreign = True
                i = n
                break
            b = buf[i]
            i += 1
            if b in (0x0a, 0x0d):
                self._end_line(terminated=True)
                self._mark_boundary(i)
            else:
                if b not in _TEXT_BYTES:
                    self._run_dirty = True
                self._line.append(b)
        self._pos = i

    def _mark_boundary(self, i: int) -> None:
        self._boundary = i
        self._boundary_state = (True, self._run_dirty)

    def _pieces(self, text: str):
        if self.query:
            text = text.replace(self.query, "\n")
        return [p for p in (_strip_prompt(x) for x in text.split("\n")) if p]

    def _answers(self, piece: str) -> bool:
        return (_is_int_line(piece) or _is_error_line(piece)
                or (self._errq and bool(_ERROR_QUEUE_LINE.match(piece))))

    def _end_line(self, terminated: bool) -> None:
        raw = self._line.decode("latin-1")
        whole = self._line_whole and terminated
        self._line.clear()
        self._line_whole = True
        for n, piece in enumerate(self._pieces(raw)):
            if whole or n > 0:
                self._run_lines.append(piece)
                if not self._run_dirty:
                    self._fresh.append(piece)
                if self._answers(piece):
                    self._run_answers = True
                    self._answer_shape = True
                else:
                    self.foreign = True
            elif terminated:
                self.foreign = True              # a line cut at the start

    def _end_run(self, final: bool) -> None:
        """A frame (or the end of the read) ends the run: its unterminated
        line is a fragment, and its lines count only if it is clean."""
        if self._line:
            frag = _strip_prompt(self._line.decode("latin-1"))
            if final:
                self.tail = frag
            if frag and not (_PROMPT.startswith(frag.upper())
                             or self.query.upper().startswith(frag.upper())
                             or (final and _is_int_line(frag))):
                self.foreign = True
            if not final:
                self._line.clear()
        if self._run_dirty:
            self.foreign = True
        else:
            self.lines.extend(self._run_lines)
            self._has_answer = self._has_answer or self._run_answers
        self._run_lines = []
        self._run_answers = False
        if not final:
            self._run_dirty = False
            self._line_whole = True

    # -- results ------------------------------------------------------------
    def _peek(self) -> Optional["_InBandReader"]:
        """The bytes still waiting on a frame claim, judged as if the read
        ended now (a finished reader over them, continuing the current
        run), or None when nothing waits. Bounded: at most one claim."""
        if self._finished or self._pos >= len(self._buf):
            return None
        peek = _InBandReader(self.query, synced=self._line_whole,
                             dirty=self._run_dirty, errq=self._errq)
        peek._line = bytearray(self._line)
        return peek.feed(bytes(self._buf[self._pos:])).finish()

    def answered(self) -> bool:
        """True when a line that can answer the query has arrived: an
        integer, a SCPI error (or, for SYSTem:ERRor?, its reply). It only
        ends the wait: a line of a dirty run answers the wait but is never
        a candidate. Bytes still waiting on a frame claim are judged as if
        the read ended now, so a reply at the end is seen without waiting
        for bytes that may never come."""
        if self._answer_shape:
            return True
        peek = self._peek()
        return peek is not None and peek._answer_shape

    def fresh_lines(self) -> List[str]:
        """Whole lines of clean text since the last call, then those the
        waiting bytes would give if the read ended now (those are given
        again until they are walked)."""
        out, self._fresh = self._fresh, []
        peek = self._peek()
        return out + (peek._fresh if peek is not None else [])

    def candidates(self) -> List[int]:
        return [int(x) for x in self.lines if _is_int_line(x)]

    def has_error_line(self) -> bool:
        return any(_is_error_line(x) for x in self.lines)

    def carry(self):
        """(bytes, synced, dirty) for the next read: what follows the last
        frame end or line break, which this read could not resolve."""
        rest = bytes(self._buf[self._boundary:])
        if len(rest) > _CARRY_CAP:
            return b"", False, True
        synced, dirty = self._boundary_state
        return rest, synced, dirty


def _read_text(raw: Any, query: str, errq: bool = False) -> _InBandReader:
    """A finished _InBandReader over ``raw`` read from a synced start."""
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    return _InBandReader(query, errq=errq).feed(bytes(raw or b"")).finish()


def reply_int_candidates(raw: Any, query: str) -> List[int]:
    """Every integer a whole line of ``raw`` could be the reply to ``query``
    (see _InBandReader). Pure."""
    return _read_text(raw, query).candidates()


def reply_is_complete(raw: Any, query: str) -> bool:
    """True when a WHOLE line of ``raw`` can answer ``query``: an integer
    candidate or a SCPI error. Stream frames never complete a reply, and
    neither does a fragment (r3 #0). Pure."""
    return _read_text(raw, query).answered()


def reply_has_foreign_lines(raw: Any, query: str) -> bool:
    """True when ``raw``, collected after writing ``query``, holds bytes
    that are not a clean SCPI reply: a stream frame, a dirty run, a whole
    line that is not a bare integer or a SCPI error, or an unterminated
    rest that is not a piece of the prompt, the echo or a number. Such a
    read is NOISY, and a noisy read is never trusted alone (see
    SerialInterface._read_state). It decides nothing else: bytes never
    decide a STOP (#299 r3). Pure."""
    return _read_text(raw, query).foreign


def drain_output_bounded(port, deadline_s: float) -> None:
    """Wait, BOUNDED, for ``port``'s OS output queue to empty. No ``flush()``.

    The one implementation of the bounded drain (#259, #262, #263); see
    SerialInterface._drain_bounded for why there is no ``flush()`` after it.
    Takes the port explicitly so a caller holding its own reference
    (query_binary, the SD getters, streaming's START) drains THAT port.

    Raises ``serial.SerialTimeoutException`` if the queue does not empty in
    time, or if the port exposes no ``out_waiting`` (an unbounded flush would
    be the fail-open).
    """
    end = time.monotonic() + deadline_s
    try:
        pending = port.out_waiting
    except (AttributeError, NotImplementedError) as exc:
        raise serial.SerialTimeoutException(
            "this port exposes no out_waiting, so the drain cannot be "
            "bounded; refusing an unbounded flush"
        ) from exc
    while pending:
        if time.monotonic() >= end:
            raise serial.SerialTimeoutException(
                f"output buffer still holds {pending} byte(s) after "
                f"{deadline_s:.1f}s"
            )
        time.sleep(0.01)
        pending = port.out_waiting


@dataclass
class TransportStatusEventArgs:
    """Payload for :class:`StreamTransport` status-change callbacks.

    Ports the C# ``TransportStatusEventArgs`` (subclass of ``EventArgs``).
    Python uses plain callables instead of the .NET event pattern, so the
    sender argument is dropped -- subscribers already know who they
    subscribed to.
    """

    is_connected: bool
    connection_info: str
    error: Optional[BaseException] = None
    # Which connection the event is about, for transports that number them
    # (TcpStreamTransport.session). None means "the current one".
    session: Optional[int] = None


@dataclass
class ConnectionRetryOptions:
    """Retry/backoff configuration for :meth:`StreamTransport.connect`.

    Ports the C# ``ConnectionRetryOptions``. Durations are floats in
    seconds (Pythonic) instead of ``System.TimeSpan``.

    Values are checked when set, at construction or later, as upstream's
    setters check them (daqifi-core 14fb907): at least one attempt,
    non-negative delays, a backoff multiplier of at least 1, and a
    connection timeout of at least 1 ms. An invalid value raises
    :class:`ValueError` (a non-number, :class:`TypeError`) instead of
    being retried with backoff or skipping every attempt.
    """

    max_attempts: int = 3
    initial_delay: float = 1.0          # seconds
    max_delay: float = 30.0             # seconds
    backoff_multiplier: float = 2.0
    connection_timeout: float = 5.0     # seconds
    enabled: bool = True

    def __setattr__(self, name: str, value: Any) -> None:
        _validate_retry_option(name, value)
        super().__setattr__(name, value)

    @classmethod
    def no_retry(cls) -> "ConnectionRetryOptions":
        """Equivalent to C# ``ConnectionRetryOptions.NoRetry``."""
        return cls(enabled=False, max_attempts=1)

    @classmethod
    def fast(cls) -> "ConnectionRetryOptions":
        """Equivalent to C# ``ConnectionRetryOptions.Fast``."""
        return cls(
            max_attempts=3,
            initial_delay=0.5,
            max_delay=5.0,
            backoff_multiplier=1.5,
            connection_timeout=3.0,
        )

    @classmethod
    def resilient(cls) -> "ConnectionRetryOptions":
        """Equivalent to C# ``ConnectionRetryOptions.Resilient``."""
        return cls(
            max_attempts=5,
            initial_delay=2.0,
            max_delay=60.0,
            backoff_multiplier=2.5,
            connection_timeout=10.0,
        )

    def calculate_delay(self, attempt_number: int) -> float:
        """Exponential-backoff delay (seconds) for a 1-based attempt number."""
        if attempt_number <= 1:
            return 0.0
        delay = self.initial_delay * (self.backoff_multiplier ** (attempt_number - 2))
        return min(delay, self.max_delay)


_NOT_FOUND_ERRNOS = {errno.ENOENT, errno.ENODEV, errno.ENXIO}
_IN_USE_ERRNOS = {errno.EBUSY, errno.EAGAIN, errno.EWOULDBLOCK}
_DENIED_ERRNOS = {errno.EACCES, errno.EPERM}


def classify_serial_open_error(exc: BaseException, platform: Optional[str] = None):
    """Why a serial port didn't open, from the error the open raised
    (port of daqifi-core da74a4c's classification, on what pyserial
    reports).

    POSIX pyserial carries the ``errno``: ENOENT/ENODEV/ENXIO is a
    missing port; EBUSY, or EAGAIN from the exclusive lock, is a port in
    use; EACCES/EPERM is a permission gate (``dialout``). Windows pyserial
    carries no errno, only the ``WinError`` text: "cannot find the file"
    is a missing port, and "Access is denied" is a port another program
    holds (Windows has no permission gate on COM ports). Anything else is
    UNKNOWN. The error's cause and context are searched too.
    """
    from ..exceptions import SerialPortConnectFailure as F

    platform = platform or sys.platform
    seen = set()
    chain = []
    node: Optional[BaseException] = exc
    while node is not None and id(node) not in seen:
        seen.add(id(node))
        chain.append(node)
        node = node.__cause__ or node.__context__
    for err in chain:
        if isinstance(err, FileNotFoundError):
            return F.NOT_FOUND
        code = getattr(err, "errno", None)
        if isinstance(code, int):
            if code in _NOT_FOUND_ERRNOS:
                return F.NOT_FOUND
            if code in _IN_USE_ERRNOS:
                return F.IN_USE
            if code in _DENIED_ERRNOS:
                return F.IN_USE if platform.startswith("win") else F.ACCESS_DENIED
        text = str(err).lower()
        if "cannot find the file" in text or "filenotfounderror" in text:
            return F.NOT_FOUND
        if "exclusively lock" in text or "resource busy" in text:
            return F.IN_USE
        if "access is denied" in text or "permissionerror" in text:
            return F.IN_USE if platform.startswith("win") else F.ACCESS_DENIED
    return F.UNKNOWN


def serial_open_error(port: str, exc: BaseException):
    """A :class:`SerialPortConnectError` for ``exc``, raised opening ``port``."""
    from ..exceptions import SerialPortConnectError

    return SerialPortConnectError(port, classify_serial_open_error(exc), str(exc))


def _validate_retry_option(name: str, value: Any) -> None:
    if name == "enabled":
        return
    if name not in (
        "max_attempts", "initial_delay", "max_delay", "backoff_multiplier",
        "connection_timeout",
    ):
        return
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a number (got {value!r}).")
    if name == "max_attempts":
        if not isinstance(value, int) or value < 1:
            raise ValueError(
                f"max_attempts must be an integer of at least 1 (got {value!r}): "
                "at least one connection attempt must be allowed."
            )
        return
    if math.isnan(value) or math.isinf(value):
        raise ValueError(f"{name} must be finite (got {value!r}).")
    if name in ("initial_delay", "max_delay") and value < 0:
        raise ValueError(f"{name} must not be negative (got {value!r}).")
    if name == "backoff_multiplier" and value < 1:
        raise ValueError(f"backoff_multiplier must be at least 1 (got {value!r}).")
    if name == "connection_timeout" and value < 0.001:
        raise ValueError(
            f"connection_timeout must be at least 1 ms (got {value!r} s)."
        )


@runtime_checkable
class StreamTransport(Protocol):
    """Structural protocol for a stream-based transport.

    Ports the C# ``IStreamTransport`` interface. A transport abstracts
    the underlying connection (TCP, UDP, serial, ...) and exposes a
    file-like ``stream`` for message producers and consumers.

    **Divergence from upstream (sync only):** the C# interface declares
    both sync (``Connect``/``Disconnect``) and async (``ConnectAsync``/
    ``DisconnectAsync``) entry points. The Python project is wholly
    synchronous (``pyserial`` blocks, no ``asyncio`` elsewhere in the
    package), so per the project's port convention -- *Task<T> -> sync
    return when the project doesn't use asyncio* -- only the sync pair
    is exposed. If/when an asyncio variant is added, mirror these as
    ``connect_async``/``disconnect_async`` returning
    ``Awaitable[None]``.

    **Lifecycle:** ``IDisposable`` maps to :meth:`close` (matching
    :class:`SerialInterface`/:class:`MessageProducer` in this module);
    implementations may additionally provide ``__enter__``/``__exit__``
    for ``with`` blocks.

    **Status notifications:** the upstream ``event
    EventHandler<TransportStatusEventArgs>`` becomes a list of plain
    callbacks via :meth:`add_status_changed` / :meth:`remove_status_changed`.

    Properties
    ----------
    stream:
        File-like object used for read/write. ``None`` until connected.
    is_connected:
        ``True`` while the transport is connected.
    connection_info:
        Human-readable description of the underlying connection.
    """

    @property
    def stream(self) -> Optional[IO[bytes]]:
        ...

    @property
    def is_connected(self) -> bool:
        ...

    @property
    def connection_info(self) -> str:
        ...

    def add_status_changed(
        self, handler: Callable[[TransportStatusEventArgs], None]
    ) -> None:
        ...

    def remove_status_changed(
        self, handler: Callable[[TransportStatusEventArgs], None]
    ) -> None:
        ...

    def connect(self, retry_options: Optional[ConnectionRetryOptions] = None) -> None:
        """Open the transport. ``retry_options=None`` means a single attempt."""
        ...

    def disconnect(self) -> None:
        """Close the transport."""
        ...

    def close(self) -> None:
        """Release any owned resources (Pythonic ``IDisposable.Dispose``)."""
        ...


@runtime_checkable
class IDataSample(Protocol):
    """Structural protocol for a single data sample from a channel.

    Ports the C# ``IDataSample`` interface from
    ``Daqifi.Core/Channel/IDataSample.cs``. A sample carries a timestamp
    plus a numeric value.

    **Read/write semantics:** Python ``Protocol`` cannot easily express
    "getter-only" vs "getter+setter" the way C# can. By convention here:

    - ``timestamp`` ports the upstream ``DateTime Timestamp { get; }``
      (read-only) and is exposed as a ``@property`` getter only.
    - ``value`` ports the upstream ``double Value { get; set; }``
      (read/write); implementations should expose it as a settable
      attribute (either a plain instance attribute or a ``@property``
      with a paired setter).

    ``DateTime`` maps to :class:`datetime.datetime` per the project
    BCL mapping.

    The concrete implementation in this module is :class:`DataSample`.
    """

    @property
    def timestamp(self) -> datetime:
        ...

    # Plain attribute (not a property) so type checkers recognize the
    # writable shape promised by the docstring above. A property-only
    # declaration is implicitly read-only to a Protocol consumer
    # (Qodo PR 17 pass 30 #1).
    value: float


@dataclass
class DataSample:
    """Concrete data sample carrying a timestamp and numeric value.

    Ports the C# ``DataSample`` class from
    ``Daqifi.Core/Channel/DataSample.cs``, which implements ``IDataSample``.
    Structurally satisfies the :class:`IDataSample` Protocol.

    Upstream exposes two constructors -- a parameterless one defaulting
    ``Timestamp`` to ``DateTime.UtcNow`` and ``Value`` to ``0.0``, and an
    explicit one. Python collapses both into a single ``@dataclass`` with
    ``timestamp`` defaulting to ``datetime.now(timezone.utc)`` (the project
    BCL mapping for ``DateTime.UtcNow``) and ``value`` defaulting to
    ``0.0``.

    Per the protocol contract, ``timestamp`` is conceptually read-only
    (the upstream property is ``init``-only) while ``value`` is mutable
    (upstream is ``get; set;``). The dataclass is intentionally not
    ``frozen`` so callers can rebind ``value``; treat ``timestamp`` as
    immutable by convention.
    """

    timestamp: datetime = field(
        default_factory=lambda: datetime.now(timezone.utc)
    )
    value: float = 0.0

    def __str__(self) -> str:
        # Match upstream ToString format: "yyyy-MM-dd HH:mm:ss.fff - value"
        # Python ``%f`` is microseconds (6 digits); slice to milliseconds
        # for parity with C# ``fff``.
        ts = self.timestamp.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        return f"{ts} - {self.value}"


@dataclass(frozen=True)
class SampleReceivedEventArgs:
    """Payload for channel ``SampleReceived`` callbacks.

    Ports the C# ``SampleReceivedEventArgs`` (subclass of ``EventArgs``)
    from ``Daqifi.Core/Channel/SampleReceivedEventArgs.cs``. Per the
    project port convention -- *EventArgs subclass -> @dataclass (frozen
    if the event payload is read-only)* -- and because the upstream
    ``Sample`` is getter-only (set once in the constructor, never
    reassigned), this dataclass is ``frozen=True``.

    The C# ctor enforces non-null via ``ArgumentNullException``; per
    project convention that maps to ``ValueError`` (a value-domain
    contract violation, not a type mismatch).

    The field is typed against the :class:`IDataSample` Protocol rather
    than the concrete :class:`DataSample` class, so any structurally
    conforming sample (e.g. a future channel-specific subclass) is
    accepted.
    """

    sample: "IDataSample"

    def __post_init__(self) -> None:
        if self.sample is None:
            raise ValueError("Sample cannot be None.")


@runtime_checkable
class OutboundMessage(Protocol[T]):
    """Structural protocol for a message destined for a DAQiFi device.

    Mirrors the C# ``IOutboundMessage<T>`` contract: a payload accessor plus
    a serialization hook used by producers to obtain wire bytes.
    """

    data: T

    def get_bytes(self) -> bytes:
        """Return the wire-format byte payload for transmission."""
        ...


@dataclass
class ScpiMessage:
    """Outbound SCPI (Standard Commands for Programmable Instruments) message.

    Concrete implementation of the :class:`OutboundMessage` Protocol carrying a
    SCPI command string. Ports the C# ``ScpiMessage`` class. ``get_bytes()``
    returns the ASCII-encoded command terminated by ``\\r\\n``, matching the
    upstream wire format.
    """

    data: str

    def get_bytes(self) -> bytes:
        """Return the ASCII bytes for transmission, with CRLF terminator.

        Strips a pre-existing trailing CRLF so callers passing
        ``"*IDN?\\r\\n"`` don't double-terminate, and surfaces a clear
        :class:`ValueError` for non-ASCII payloads instead of leaking
        :class:`UnicodeEncodeError` from deep in the encode call.
        """
        command = self.data.rstrip("\r\n") + "\r\n"
        try:
            return command.encode("ascii")
        except UnicodeEncodeError as exc:
            raise ValueError("SCPI command must be ASCII.") from exc


@runtime_checkable
class MessageParser(Protocol[T]):
    """Structural protocol for message parsers.

    Ports the C# ``IMessageParser<T>`` interface from
    ``Daqifi.Core/Communication/Consumers/IMessageParser.cs``. A parser
    consumes raw bytes and returns parsed messages plus the number of
    bytes consumed. The ``out int consumedBytes`` upstream parameter
    becomes the second tuple element since Python has no ``out`` params
    (mirrors :class:`LineBasedMessageParser`).
    """

    def parse_messages(
        self, data: bytes
    ) -> Tuple[List["IInboundMessage[T]"], int]:
        ...


@runtime_checkable
class IInboundMessage(Protocol[T]):
    """Structural protocol for a message containing data received from the device.

    Mirrors the C# ``IInboundMessage<out T>`` contract: a single read-only
    payload accessor. The C# interface uses ``out`` for covariance; Python's
    structural typing handles variance at type-check time, so no special
    annotation is required at runtime.

    Mirrors the shape of :class:`OutboundMessage` (the inbound counterpart);
    concrete implementations expose ``data`` as a plain attribute or property.
    """

    data: T


@dataclass
class GenericInboundMessage(Generic[T]):
    """Generic concrete :class:`IInboundMessage` carrying any payload type.

    Ports the C# ``GenericInboundMessage<T>`` class. A thin generic wrapper
    around a single ``data`` field that structurally satisfies the
    :class:`IInboundMessage` Protocol. Useful when consumers need a
    type-tagged inbound envelope but no extra parsing/serialization logic.
    """

    data: T


@dataclass
class TextInboundMessage:
    """Inbound text message (concrete :class:`IInboundMessage` ``[str]``).

    Ports the C# ``TextInboundMessage`` class. Defined upstream as a
    sibling of ``LineBasedMessageParser`` in the same source file; ported
    here in isolation since the parser itself is not yet ported. The class
    structurally satisfies the :class:`IInboundMessage` Protocol when ``T``
    is bound to ``str``; equivalent to ``GenericInboundMessage[str]`` but
    kept as a distinct named type to mirror upstream semantics (the parser
    constructs ``new TextInboundMessage(...)`` explicitly).
    """

    data: str


@runtime_checkable
class MessageProducer(Protocol[T]):
    """Structural protocol for background message producers.

    Ports the C# ``IMessageProducer<T>`` interface. A producer owns the
    lifecycle of a queued, asynchronous send pipeline to a device. The
    Python project currently ships only the synchronous
    :class:`SerialInterface`; this protocol defines the contract that future
    threaded/async producers should satisfy. Structural typing means
    implementations need not inherit from this class -- duck typing is
    sufficient.

    Methods
    -------
    start():
        Begin background message processing.
    stop():
        Stop immediately, discarding any queued messages.
    stop_safely(timeout_ms=1000):
        Stop after draining the queue (or until timeout). Returns True
        when the queue drained cleanly, False on timeout.
    send(message):
        Enqueue an :class:`OutboundMessage` for transmission.
    close():
        Release any owned resources (the Pythonic equivalent of the
        upstream's ``IDisposable``).

    Properties
    ----------
    queued_message_count:
        Number of messages currently awaiting send.
    is_running:
        True while the producer's background processing is active.
    """

    @property
    def queued_message_count(self) -> int:
        ...

    @property
    def is_running(self) -> bool:
        ...

    def start(self) -> None:
        ...

    def stop(self) -> None:
        ...

    def stop_safely(self, timeout_ms: int = 1000) -> bool:
        ...

    def send(self, message: OutboundMessage[T]) -> None:
        ...

    def close(self) -> None:
        ...


@dataclass
class MessageReceivedEventArgs(Generic[T]):
    """Payload for :class:`MessageConsumer` ``MessageReceived`` callbacks.

    Ports the C# ``MessageReceivedEventArgs<T>`` (subclass of ``EventArgs``).
    Python uses plain callables instead of the .NET event pattern, so the
    sender argument is dropped -- subscribers already know who they
    subscribed to.

    The ``message`` field carries the parsed inbound message payload (the
    upstream type is ``IInboundMessage<T>``; an inbound-message Protocol is
    not yet ported, so the field is typed as the generic ``T`` payload --
    swap to the Protocol once it lands).

    The ``timestamp`` defaults to ``datetime.now(timezone.utc)`` at
    construction time so the value is timezone-aware (matches the upstream
    ``DateTime.UtcNow`` semantics; `utcnow()` returns a naive datetime and
    is deprecated in Python 3.12+).
    """

    message: T
    raw_data: bytes
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass
class MessageConsumerErrorEventArgs:
    """Payload for :class:`MessageConsumer` ``ErrorOccurred`` callbacks.

    Ports the C# ``MessageConsumerErrorEventArgs`` (subclass of ``EventArgs``).
    The C# ctor enforces a non-null ``error``; Python uses the type hint
    plus normal call-site discipline (raise ``TypeError`` only if a caller
    passes ``None``).
    """

    error: BaseException
    raw_data: Optional[bytes] = None
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@runtime_checkable
class MessageConsumer(Protocol[T]):
    """Structural protocol for background message consumers.

    Ports the C# ``IMessageConsumer<T>`` interface. A consumer owns the
    lifecycle of a queued, asynchronous *receive* pipeline: it reads bytes
    from a transport, parses them into ``T``-typed messages, and notifies
    subscribers. The Python project currently ships only the synchronous
    :class:`SerialInterface`; this protocol defines the contract that future
    threaded/async consumers should satisfy.

    **Lifecycle:** ``IDisposable`` maps to :meth:`close` (matching
    :class:`StreamTransport`/:class:`MessageProducer` in this module);
    implementations may additionally provide ``__enter__``/``__exit__``
    for ``with`` blocks.

    **Event notifications:** the upstream ``event EventHandler<...>``
    members become add/remove callback pairs, mirroring
    :class:`StreamTransport` (``add_status_changed`` / ``remove_status_changed``):

    - ``MessageReceived`` -> :meth:`add_message_received` /
      :meth:`remove_message_received`
    - ``ErrorOccurred`` -> :meth:`add_error_occurred` /
      :meth:`remove_error_occurred`

    Methods
    -------
    start():
        Begin background message reading.
    stop():
        Stop immediately, discarding any in-flight processing.
    stop_safely(timeout_ms=1000):
        Stop after letting current processing complete (or until timeout).
        Returns True when stopped cleanly, False on timeout.
    clear_buffer():
        Drop any buffered bytes from the underlying stream and internal
        buffers (useful after a WiFi reconnect that left stale data).
    close():
        Release any owned resources (Pythonic ``IDisposable.Dispose``).

    Properties
    ----------
    is_running:
        True while the consumer's background processing is active.
    queued_message_count:
        Number of messages currently awaiting processing.
    """

    @property
    def is_running(self) -> bool:
        ...

    @property
    def queued_message_count(self) -> int:
        ...

    def add_message_received(
        self, handler: Callable[[MessageReceivedEventArgs[T]], None]
    ) -> None:
        ...

    def remove_message_received(
        self, handler: Callable[[MessageReceivedEventArgs[T]], None]
    ) -> None:
        ...

    def add_error_occurred(
        self, handler: Callable[[MessageConsumerErrorEventArgs], None]
    ) -> None:
        ...

    def remove_error_occurred(
        self, handler: Callable[[MessageConsumerErrorEventArgs], None]
    ) -> None:
        ...

    def start(self) -> None:
        ...

    def stop(self) -> None:
        ...

    def stop_safely(self, timeout_ms: int = 1000) -> bool:
        ...

    def clear_buffer(self) -> None:
        ...

    def close(self) -> None:
        ...


@dataclass
class DeviceStatusEventArgs:
    """Payload for :class:`Device` ``StatusChanged`` callbacks.

    Ports the C# ``DeviceStatusEventArgs`` (subclass of ``EventArgs``).
    Python uses plain callables instead of the .NET event pattern, so
    the sender argument is dropped -- subscribers already know who they
    subscribed to (mirrors :class:`TransportStatusEventArgs`).
    """

    status: ConnectionStatus


@runtime_checkable
class Device(Protocol):
    """Structural protocol for all DAQiFi devices.

    Ports the C# ``IDevice`` interface from
    ``Daqifi.Core/Device/IDevice.cs``. The base contract every device --
    serial, USB-HID, TCP, UDP -- satisfies. Implementations expose
    identity (name, ip), connection lifecycle, status notifications, and
    outbound messaging.

    **Lifecycle:** the upstream ``Connect``/``Disconnect`` are sync;
    Python keeps the same pair (the project is wholly synchronous --
    see :class:`StreamTransport` for the rationale).

    **Status notifications:** the upstream ``event
    EventHandler<DeviceStatusEventArgs>`` becomes a list of plain
    callbacks via :meth:`add_status_changed` / :meth:`remove_status_changed`,
    matching the established pattern across this module.

    **Message receipt:** the upstream ``event
    EventHandler<MessageReceivedEventArgs>`` becomes
    :meth:`add_message_received` / :meth:`remove_message_received`.
    """

    @property
    def name(self) -> str:
        ...

    @property
    def ip_address(self) -> Optional[str]:
        """IPv4 address string, or ``None`` for non-network transports."""
        ...

    @property
    def is_connected(self) -> bool:
        ...

    @property
    def status(self) -> ConnectionStatus:
        ...

    def add_status_changed(
        self, handler: Callable[[DeviceStatusEventArgs], None]
    ) -> None:
        ...

    def remove_status_changed(
        self, handler: Callable[[DeviceStatusEventArgs], None]
    ) -> None:
        ...

    def add_message_received(
        self, handler: Callable[[MessageReceivedEventArgs[Any]], None]
    ) -> None:
        ...

    def remove_message_received(
        self, handler: Callable[[MessageReceivedEventArgs[Any]], None]
    ) -> None:
        ...

    def connect(self) -> None:
        ...

    def disconnect(self) -> None:
        ...

    def send(self, message: "OutboundMessage[Any]") -> None:
        ...


@runtime_checkable
class StreamingDevice(Device, Protocol):
    """Structural protocol for a device that supports data streaming.

    Ports the C# ``IStreamingDevice`` interface from
    ``Daqifi.Core/Device/IStreamingDevice.cs`` (extends ``IDevice``).
    Adds a streaming-frequency control plus start/stop hooks for the
    sample stream.
    """

    @property
    def streaming_frequency(self) -> int:
        """Streaming frequency in Hz."""
        ...

    @streaming_frequency.setter
    def streaming_frequency(self, value: int) -> None:
        ...

    @property
    def is_streaming(self) -> bool:
        ...

    def start_streaming(self) -> None:
        ...

    def stop_streaming(self) -> None:
        ...


@runtime_checkable
class HidDeviceEnumerator(Protocol):
    """Structural protocol for HID device discovery.

    Ports the C# ``IHidDeviceEnumerator`` interface from
    ``Daqifi.Core/Communication/Transport/IHidDeviceEnumerator.cs``.
    Used by bootloader/firmware-update flows to find candidate USB-HID
    devices.

    **Sync only:** the upstream signature is ``Task<IReadOnlyList<...>>``;
    per the project convention (no asyncio) this is exposed as a sync
    method returning a ``Sequence[HidDeviceInfo]``.
    """

    def enumerate(
        self,
        vendor_id: Optional[int] = None,
        product_id: Optional[int] = None,
    ) -> "Sequence[HidDeviceInfo]":
        ...


@runtime_checkable
class HidTransport(Protocol):
    """Structural protocol for USB HID bootloader communication.

    Ports the C# ``IHidTransport`` interface from
    ``Daqifi.Core/Communication/Transport/IHidTransport.cs``. Provides
    connect/disconnect, raw read/write of HID report payloads, and
    timeouts.

    **Sync only:** upstream declares paired sync + async APIs; per the
    project convention only the sync pair is exposed (mirrors
    :class:`StreamTransport`).

    **Lifecycle:** ``IDisposable`` -> :meth:`close`.

    **Timeouts:** ``TimeSpan`` -> :class:`datetime.timedelta` (the
    Pythonic equivalent that preserves microsecond precision).
    """

    @property
    def is_connected(self) -> bool:
        ...

    @property
    def vendor_id(self) -> Optional[int]:
        """USB VID of the connected device, or ``None`` when disconnected."""
        ...

    @property
    def product_id(self) -> Optional[int]:
        """USB PID of the connected device, or ``None`` when disconnected."""
        ...

    @property
    def serial_number(self) -> Optional[str]:
        ...

    @property
    def device_path(self) -> Optional[str]:
        ...

    @property
    def read_timeout(self) -> timedelta:
        ...

    @read_timeout.setter
    def read_timeout(self, value: timedelta) -> None:
        ...

    @property
    def write_timeout(self) -> timedelta:
        ...

    @write_timeout.setter
    def write_timeout(self, value: timedelta) -> None:
        ...

    def connect(
        self,
        vendor_id: int,
        product_id: int,
        serial_number: Optional[str] = None,
        device_path: Optional[Union[str, bytes]] = None,
    ) -> None:
        ...

    def write(self, data: bytes) -> None:
        ...

    def read(self, timeout: Optional[timedelta] = None) -> bytes:
        ...

    def disconnect(self) -> None:
        ...

    def close(self) -> None:
        ...


# UDP endpoint as a plain ``(host, port)`` tuple -- the Pythonic
# equivalent of ``System.Net.IPEndPoint`` (matches socket-module
# conventions; e.g. ``socket.sendto(data, (host, port))``).
UdpEndPoint = Tuple[str, int]


@runtime_checkable
class UdpTransport(Protocol):
    """Structural protocol for UDP broadcast/unicast transport.

    Ports the C# ``IUdpTransport`` interface from
    ``Daqifi.Core/Communication/Transport/IUdpTransport.cs``. Used
    primarily for device discovery and UDP-based messaging.

    **Sync only:** upstream declares paired sync + async APIs; per the
    project convention only the sync pair is exposed.

    **Endpoints:** upstream uses ``System.Net.IPEndPoint``; the Python
    port follows the standard library's ``(host, port)`` tuple
    convention (see :data:`UdpEndPoint`).

    **Status notifications:** ``event
    EventHandler<TransportStatusEventArgs>`` -> add/remove pair.

    **Lifecycle:** ``IDisposable`` -> :meth:`close`.
    """

    @property
    def is_open(self) -> bool:
        ...

    @property
    def connection_info(self) -> str:
        ...

    def add_status_changed(
        self, handler: Callable[[TransportStatusEventArgs], None]
    ) -> None:
        ...

    def remove_status_changed(
        self, handler: Callable[[TransportStatusEventArgs], None]
    ) -> None:
        ...

    def open(self) -> None:
        ...

    def close(self) -> None:
        ...

    def send_broadcast(self, data: bytes, port: int) -> None:
        """Broadcast ``data`` to ``port`` on the default broadcast address."""
        ...

    def send_broadcast_to(self, data: bytes, end_point: UdpEndPoint) -> None:
        """Broadcast ``data`` to a specific endpoint.

        Mirrors the C# overload ``SendBroadcastAsync(byte[], IPEndPoint)``.
        Python doesn't dispatch on argument types, so the targeted
        variant gets a distinct name.
        """
        ...

    def send_unicast(self, data: bytes, end_point: UdpEndPoint) -> None:
        ...

    def receive(
        self, timeout: Optional[timedelta] = None
    ) -> Optional[Tuple[bytes, UdpEndPoint]]:
        """Receive one datagram. Returns ``None`` on timeout."""
        ...


@dataclass(frozen=True)
class HidDeviceInfo:
    """Metadata for a discovered HID device.

    Ports the C# ``HidDeviceInfo`` sealed class from
    ``Daqifi.Core/Communication/Transport/HidDeviceInfo.cs``. All fields
    are init-only upstream (private setters), so the Python port is a
    ``frozen=True`` dataclass -- attempts to mutate after construction
    raise ``FrozenInstanceError`` (matching upstream semantics).

    Validation: ``device_path`` must be non-empty and non-whitespace
    (mirroring the C# ``ArgumentException`` thrown when
    ``string.IsNullOrWhiteSpace(devicePath)`` is true). Per project
    convention, ``ArgumentException`` -> ``ValueError``.
    """

    vendor_id: int
    product_id: int
    device_path: str
    serial_number: Optional[str] = None
    product_name: Optional[str] = None

    def __post_init__(self) -> None:
        if not self.device_path or not self.device_path.strip():
            raise ValueError("Device path cannot be null or empty.")

    def __str__(self) -> str:
        serial_part = (
            self.serial_number
            if self.serial_number and self.serial_number.strip()
            else "unknown"
        )
        return (
            f"VID=0x{self.vendor_id:04X}, PID=0x{self.product_id:04X}, "
            f"Serial={serial_part}, Path={self.device_path}"
        )


@dataclass
class DeviceConnectionOptions:
    """Configuration options for device connection behavior.

    Ports the C# ``DeviceConnectionOptions`` class from
    ``Daqifi.Core/Device/DeviceConnectionOptions.cs``. Settings class with
    mutable fields plus a trio of named presets exposed as ``@classmethod``
    factories.

    The C# presets are read-only static *properties* of the form
    ``=> new() {...}`` -- each access constructs a fresh instance. Per the
    project port convention for that pattern, they map to ``@classmethod``
    factories (NOT module-level singletons, which would share mutable
    state across callers).

    ``connection_retry`` is ``None`` by default, meaning the transport's
    own default behavior applies (matching the upstream nullable
    ``ConnectionRetryOptions?``).
    """

    device_name: str = "DAQiFi Device"
    connection_retry: Optional[ConnectionRetryOptions] = None
    initialize_device: bool = True

    @classmethod
    def default(cls) -> "DeviceConnectionOptions":
        """Default configuration: no transport retry override, init enabled."""
        return cls()

    @classmethod
    def fast(cls) -> "DeviceConnectionOptions":
        """Optimized for fast connections (uses ``ConnectionRetryOptions.fast``)."""
        return cls(connection_retry=ConnectionRetryOptions.fast())

    @classmethod
    def resilient(cls) -> "DeviceConnectionOptions":
        """Optimized for slow/unreliable connections (uses ``ConnectionRetryOptions.resilient``)."""
        return cls(connection_retry=ConnectionRetryOptions.resilient())


class DeviceType(IntEnum):
    """DAQiFi device family identifier.

    Stub-port of the C# ``DeviceType`` enum from
    ``Daqifi.Core/Device/DeviceType.cs`` (not yet ported as its own module
    -- inlined here per the project's transitive-un-ported-type convention
    until a dedicated home is created). Matches the upstream integer values
    so wire-format/stored representations stay compatible.

    TODO(port): move to a dedicated ``daqifi/_internal/device.py`` once
    the Device shard grows beyond comm-coupled types.
    """

    UNKNOWN = 0
    NYQUIST_1 = 1
    NYQUIST_2 = 2
    NYQUIST_3 = 3


class ConnectionType(IntEnum):
    """Transport over which a discovered device speaks.

    Ports the C# ``ConnectionType`` enum from
    ``Daqifi.Core/Device/Discovery/IDeviceInfo.cs``. ``IntEnum`` matches
    the local convention established by :class:`DeviceType`.
    """

    UNKNOWN = 0
    WIFI = 1     # WiFi/TCP connection
    SERIAL = 2   # Serial/USB connection
    HID = 3      # USB HID (bootloader mode)


@dataclass
class DeviceCapabilities:
    """Capabilities and features available on a DAQiFi device.

    Ports the C# ``DeviceCapabilities`` class from
    ``Daqifi.Core/Device/DeviceCapabilities.cs``. Mutable settings record
    with per-device-type presets exposed via the :meth:`from_device_type`
    classmethod factory (the Pythonic equivalent of the upstream
    ``static FromDeviceType`` switch-expression).

    Defaults match the C# parameterless constructor: streaming on,
    everything else off/zero, sampling rate 1000 Hz.
    """

    supports_streaming: bool = True
    has_sd_card: bool = False
    has_wifi: bool = False
    has_usb: bool = False
    analog_input_channels: int = 0
    analog_output_channels: int = 0
    digital_channels: int = 0
    max_sampling_rate: int = 1000

    @classmethod
    def from_device_type(cls, device_type: DeviceType) -> "DeviceCapabilities":
        """Create capabilities for a known device type.

        Pythonic port of the C# ``static FromDeviceType`` switch-expression.
        Uses a dict dispatch keyed on :class:`DeviceType`; unknown types
        fall back to the parameterless defaults (matching the upstream
        ``_ => new DeviceCapabilities()`` discard arm).
        """

        # All Nyquist variants currently share the same capability set
        # (matches upstream); kept as separate entries so future divergence
        # is a one-line change rather than a structural refactor.
        nyquist_caps = dict(
            supports_streaming=True,
            has_sd_card=True,
            has_wifi=True,
            has_usb=True,
            max_sampling_rate=1000,
        )
        presets = {
            DeviceType.NYQUIST_1: nyquist_caps,
            DeviceType.NYQUIST_2: nyquist_caps,
            DeviceType.NYQUIST_3: nyquist_caps,
        }
        return cls(**presets.get(device_type, {}))


def detect_device_type_from_part_number(part_number: Optional[str]) -> DeviceType:
    """Detect the device type from a part-number string.

    Port of `Daqifi.Core.Device.DeviceTypeDetector.DetectFromPartNumber`.
    Returns `DeviceType.UNKNOWN` for missing, blank, or unrecognized values.
    """
    if not part_number or not part_number.strip():
        return DeviceType.UNKNOWN
    return {
        "nq1": DeviceType.NYQUIST_1,
        "nq2": DeviceType.NYQUIST_2,
        "nq3": DeviceType.NYQUIST_3,
    }.get(part_number.strip().lower(), DeviceType.UNKNOWN)


@dataclass
class DeviceMetadata:
    """Metadata and configuration information for a DAQiFi device.

    Ports the C# ``DeviceMetadata`` class from
    ``Daqifi.Core/Device/DeviceMetadata.cs``. Twelve mutable fields with
    sensible empty/zero defaults; the ``capabilities`` field is wired to
    a fresh :class:`DeviceCapabilities` instance via ``default_factory``
    to avoid the classic shared-mutable-default trap.

    Includes a Pythonic port of ``UpdateFromProtobuf`` (as
    :meth:`update_from_protobuf`) that takes any duck-typed object
    exposing the protobuf field names. Compatible with both the
    generated google.protobuf class and test fakes.
    """

    part_number: str = ""
    serial_number: str = ""
    firmware_version: str = ""
    hardware_revision: str = ""
    device_type: DeviceType = DeviceType.UNKNOWN
    capabilities: DeviceCapabilities = field(default_factory=DeviceCapabilities)
    ip_address: str = ""
    mac_address: str = ""
    ssid: str = ""
    host_name: str = ""
    device_port: int = 0
    wifi_security_mode: int = 0
    wifi_infrastructure_mode: int = 0

    def update_from_protobuf(self, message: Any) -> None:
        """Update fields from a `DaqifiOutMessage`-shaped object.

        Conditionally copies any non-empty / non-zero fields from
        the given protobuf message. Derives `device_type` and
        `capabilities` from `device_pn` when present; decodes
        IP and MAC byte fields via :mod:`daqifi.network`.

        Mirrors the C# `DeviceMetadata.UpdateFromProtobuf`. Imports
        the network helpers lazily so this module stays free of
        cross-package import cycles.
        """
        from daqifi.network import get_ip_address_string, get_mac_address_string

        if message is None:
            raise TypeError("message must not be None")

        device_pn = getattr(message, "device_pn", "")
        if device_pn and device_pn.strip():
            self.part_number = device_pn
            self.device_type = detect_device_type_from_part_number(device_pn)
            self.capabilities = DeviceCapabilities.from_device_type(self.device_type)

        # Protobuf carries device_sn as a numeric uint, but test
        # doubles and a future schema change might pass a string.
        # `device_sn != 0` evaluates to True for an empty string,
        # which would clobber a previously-discovered serial with
        # `""` (Qodo PR 17 pass 23 #1).
        device_sn = getattr(message, "device_sn", 0)
        if isinstance(device_sn, str):
            sn_str = device_sn.strip()
            if sn_str:
                self.serial_number = sn_str
        else:
            try:
                sn_int = int(device_sn)
            except (TypeError, ValueError):
                sn_int = 0
            if sn_int != 0:
                self.serial_number = str(sn_int)

        device_fw_rev = getattr(message, "device_fw_rev", "")
        if device_fw_rev and device_fw_rev.strip():
            self.firmware_version = device_fw_rev

        device_hw_rev = getattr(message, "device_hw_rev", "")
        if device_hw_rev and device_hw_rev.strip():
            self.hardware_revision = device_hw_rev

        ssid = getattr(message, "ssid", "")
        if ssid and ssid.strip():
            self.ssid = ssid

        host_name = getattr(message, "host_name", "")
        if host_name and host_name.strip():
            self.host_name = host_name

        # Tolerate non-numeric / out-of-range values from a stub or
        # an unexpected protobuf shape — a failed cast on one field
        # shouldn't drop the rest of the metadata update (Qodo PR 17
        # pass 32 #1).
        device_port = getattr(message, "device_port", 0)
        try:
            port_int = int(device_port)
        except (TypeError, ValueError):
            port_int = 0
        if 1 <= port_int <= 65535:
            self.device_port = port_int

        wifi_security_mode = getattr(message, "wifi_security_mode", 0)
        try:
            sec_int = int(wifi_security_mode)
        except (TypeError, ValueError):
            sec_int = 0
        if sec_int > 0:
            self.wifi_security_mode = sec_int

        wifi_inf_mode = getattr(message, "wifi_inf_mode", 0)
        try:
            inf_int = int(wifi_inf_mode)
        except (TypeError, ValueError):
            inf_int = 0
        if inf_int > 0:
            self.wifi_infrastructure_mode = inf_int

        # IP / MAC decoding can raise on missing or oddly-typed
        # protobuf byte fields. Catch so a single decoder failure
        # doesn't drop the rest of the metadata update (Qodo PR 17
        # pass 10 #5).
        try:
            ip = get_ip_address_string(message)
        except Exception:
            ip = ""
        if ip:
            self.ip_address = ip

        try:
            mac = get_mac_address_string(message)
        except Exception:
            mac = ""
        if mac:
            self.mac_address = mac

        # Same hardening as the connection-info fields above (Qodo PR
        # 17 pass 33 #1 / pass 32 #1) — non-numeric values would
        # raise on the `> 0` comparison or the int() cast and drop
        # the rest of the metadata update.
        analog_in_port_num = getattr(message, "analog_in_port_num", 0)
        try:
            ai_int = int(analog_in_port_num)
        except (TypeError, ValueError):
            ai_int = 0
        if ai_int > 0:
            self.capabilities.analog_input_channels = ai_int

        analog_out_port_num = getattr(message, "analog_out_port_num", 0)
        try:
            ao_int = int(analog_out_port_num)
        except (TypeError, ValueError):
            ao_int = 0
        if ao_int > 0:
            self.capabilities.analog_output_channels = ao_int

        digital_port_num = getattr(message, "digital_port_num", 0)
        try:
            d_int = int(digital_port_num)
        except (TypeError, ValueError):
            d_int = 0
        if d_int > 0:
            self.capabilities.digital_channels = d_int


class PowerState(IntEnum):
    """Device power states (matches firmware PowerApi.h)"""
    STANDBY = 0            # MCU on if USB powered, off if battery powered
    POWERED_UP = 1         # Board fully powered (all modules active)
    POWERED_UP_EXT_DOWN = 2  # Partial power, external power disabled (low battery mode)


class PortCancelled(serial.SerialException):
    """The port's user was cancelled (given up on); nothing more may be done
    on the port but closing it."""


class _OpenDrainFailed(serial.SerialException):
    """open()'s echo-disable drain did not finish (#262): it missed its
    bound, the port failed under it (an I/O error), or the caller cancelled
    during it.

    Private: open() turns it into a refused open, with a
    SerialPortConnectError in ``last_open_error`` (or no error, for a
    cancel). It exists only so open() can tell a drain that never finished
    (fatal) from a failed write (tolerated), which share
    SerialTimeoutException otherwise.
    """


class CancellablePort:
    """A serial port that refuses every operation but ``close`` once
    ``cancel_event`` is set.

    A discovery probe abandoned after its hard timeout stops at its next
    operation: attribute reads and writes are checked, and a method is
    checked again when it is called, not only when it is looked up (in
    ``port.read(port.in_waiting)`` the ``read`` is resolved before
    ``in_waiting`` runs). The first refused operation raises
    :class:`PortCancelled`, a SerialException, which the probes already
    handle by stopping.

    This keeps an abandoned probe from acting on the board. It can't reach
    into the port's constructor or into a call already running; what stops
    such a call from touching a newer session's data is that python-core
    opens ports exclusively (see :class:`SerialInterface`), so no newer
    python-core session can open the port while the probe holds it.
    """

    _ALWAYS_ALLOWED = frozenset({"close", "is_open"})

    def __init__(self, port: Any, cancel_event: threading.Event) -> None:
        object.__setattr__(self, "_port", port)
        object.__setattr__(self, "_cancel_event", cancel_event)

    def _check(self, name: str) -> None:
        if name not in self._ALWAYS_ALLOWED and self._cancel_event.is_set():
            raise PortCancelled(f"port operation {name!r} after cancellation")

    def __getattr__(self, name: str) -> Any:
        self._check(name)
        value = getattr(self._port, name)
        if not callable(value):
            return value

        def _checked(*args: Any, **kwargs: Any) -> Any:
            self._check(name)
            return value(*args, **kwargs)

        return _checked

    def __setattr__(self, name: str, value: Any) -> None:
        self._check(name)
        setattr(self._port, name, value)


class SerialInterface:
    """Low-level serial communication with Nyquist devices"""

    def __init__(self, port: str, baudrate: int = 115200, timeout: float = 1.0):
        """
        Initialize serial connection parameters.

        Args:
            port: Serial port path (e.g., /dev/ttyACM0 on Linux, COM3 on Windows)
            baudrate: Serial baud rate (default 115200)
            timeout: Read timeout in seconds
        """
        self.port = port
        self.baudrate = baudrate
        self.timeout = timeout
        self._serial: Optional[serial.Serial] = None
        # Why the last open() failed, as a SerialPortConnectError (open()
        # returns False so discovery can go on probing).
        self.last_open_error: Optional[BaseException] = None
        # Set by a caller that has given up on this interface (a discovery
        # probe past its hard timeout): from then on the port is used for
        # nothing but closing (see CancellablePort), so a late open or a
        # stalled call can't disturb a newer session on it.
        self.cancel_event: Optional[threading.Event] = None
        # Called by open() on the freshly opened handle BEFORE this library
        # writes anything of its own, so a caller can confirm the device is
        # the one it meant to address and refuse without touching it. Set the
        # same way cancel_event is — an optional attribute, not a constructor
        # parameter — because that is the shape the one existing write-free
        # lever already uses. See open() for the contract (#259).
        self.verify: Optional[Callable[[Any], bool]] = None
        # #299: look for a session already running on the board before
        # writing anything of our own, and decide whether to stop it. Off by
        # default so discovery's probes stay as they are; NyquistDevice turns
        # it on. `stop_running`: None = stop only a USB stream to THIS port
        # (see SESSION_PROBE_WINDOW_S on who else could be reading it),
        # True = always stop, False = never.
        # See _settle_running_session for what each one does on the wire.
        self.probe_session: bool = False
        self.stop_running: Optional[bool] = None
        # What the last open() found (reset at the start of every open()).
        self.session_bytes_at_open: int = 0
        self.session_stopped_at_open: bool = False
        self.session_condition_at_open: Optional[int] = None
        # None when the state could not be read (UNKNOWN, never "idle").
        self.session_active_at_open: Optional[bool] = False
        # A USB stream to THIS port after open(), from stream-safe state
        # only (bit 4 + SYSTem:STReam:INTerface?); None = unknown.
        self.session_streaming_here_at_open: Optional[bool] = False
        # Replies cannot be read plainly after open(): a stream to this port
        # is still pouring in, or the state is unknown on a port that is not
        # quiet. The echo setter and the metadata query are skipped then.
        self.session_stream_pouring_at_open: bool = False
        # #299 r5: what the last in-band read could not resolve (bytes,
        # synced, dirty); see _InBandReader.carry.
        self._inband_carry = (b"", True, False)
        self.echo_disable_skipped: bool = False
        self.last_echo_error: Optional[BaseException] = None
        # Why the last close() could not drain, if it could not. close()
        # never raises: a dying device must not turn a finished session into
        # a teardown traceback. The fault is recorded here and close()
        # returns False, so a caller that cares can tell (#259).
        self.last_close_error: Optional[BaseException] = None
        #: Deadline for close()'s drain, in seconds. Generous on purpose: a
        #: real post-soak USB-CDC drain on this hardware has measured over
        #: 5 s and under 20 s, so a short bound would report a LIVE device as
        #: wedged — the failure this bound exists to avoid creating.
        self.close_drain_timeout: float = CLOSE_DRAIN_TIMEOUT_S
        #: Deadline for open()'s echo-disable drain, in seconds. A drain that
        #: misses it fails the open and releases the port (#262).
        self.open_drain_timeout: float = OPEN_DRAIN_TIMEOUT_S
        #: Deadline for the drain after each command write, in seconds. A
        #: drain that misses it raises instead of hanging the caller (#263).
        self.send_drain_timeout: float = SEND_DRAIN_TIMEOUT_S

    def _cancelled(self) -> bool:
        return self.cancel_event is not None and self.cancel_event.is_set()

    def _refuse_open(self, error: Optional[BaseException]) -> bool:
        """Close the port, write nothing more, and report the refusal.

        The shape is lifted from open()'s own cancel branch, which already
        had it right: close the handle, drop it, return False. Factored out
        so the verify paths cannot drift from the cancel path.
        """
        try:
            if self._serial is not None:
                self._serial.close()
        except (serial.SerialException, OSError):
            # The handle is being abandoned either way; a failure to close it
            # must not mask the refusal that got us here.
            pass
        self._serial = None
        self.last_open_error = error
        return False

    def release(self) -> None:
        """Close the underlying port and WRITE NOTHING. Idempotent.

        The release for a session that is being abandoned rather than ended
        -- an interrupt (``KeyboardInterrupt``, ``SystemExit``, ...) inside
        open() or during connect()'s initialisation (#289). close() is the
        wrong tool there: it writes ``SYSTem:ECHO 1`` and waits up to
        ``close_drain_timeout`` for it to drain, which is device I/O after
        the caller has asked to stop, and a second interrupt during that wait
        would leave the handle held again. This only closes the handle.

        A failure to close is swallowed: the caller is already propagating
        the exception that brought it here, and that exception is the one
        that must reach the user.
        """
        port = self._serial
        # Already closed (connect()'s ordinary-failure path ran close() first):
        # nothing to do, so a close is never issued twice.
        if port is None or not getattr(port, "is_open", True):
            return
        try:
            port.close()
        except (serial.SerialException, OSError):
            pass

    def open(self) -> bool:
        """
        Open serial connection.

        Sends ``SYSTem:ECHO -1`` after the port stabilizes so the
        firmware suppresses both command-echo and the ``DAQIFI>``
        prompt for the rest of the session. This matches the .NET core
        (``DisableDeviceEcho``) initialization pattern and eliminates
        the heuristic prompt/echo stripping every receive method
        otherwise has to do (closes daqifi/daqifi-python-core#2).

        The existing string-replace fallbacks in ``send_command()`` /
        ``sd_get_file*`` are intentionally retained as defense-in-depth
        for transports where the echo-disable command itself is lost
        (a flaky pre-stable USB CDC enumeration, for example).

        The port is opened exclusively (``exclusive=True``: an advisory
        ``flock`` on POSIX; Windows COM ports are exclusive anyway), so a
        second python-core session can't open it meanwhile, and one that
        tries gets an error rather than a share of this one's data.

        Returns:
            True if connection successful, False otherwise.

        Raises:
            Any ``BaseException`` that is not a port-open failure -- above all
            an interrupt (``KeyboardInterrupt``, ``SystemExit``) -- unchanged,
            after the port is released without writing (#289).
        """
        # Pick a finite POSITIVE write_timeout — the open-time echo-
        # disable write must NEVER block forever on a flaky USB CDC
        # enumeration, but timeout=0 (non-blocking write) and
        # timeout<0 (invalid) would both break the disable path.
        # (Qodo PR #55 /improve pass 1 importance 7 + pass 3
        # importance 7 — clamp to positive.)
        write_timeout = 1.0
        if self.timeout is not None and self.timeout > 0:
            write_timeout = self.timeout
        self.last_open_error = None
        self.session_bytes_at_open = 0
        self.session_stopped_at_open = False
        self.session_condition_at_open = None
        self.session_active_at_open = False
        self.session_streaming_here_at_open = False
        self.session_stream_pouring_at_open = False
        self.echo_disable_skipped = False
        self.last_echo_error = None
        try:
            self._serial = serial.Serial(
                port=self.port,
                baudrate=self.baudrate,
                timeout=self.timeout,
                write_timeout=write_timeout,
                bytesize=serial.EIGHTBITS,
                parity=serial.PARITY_NONE,
                stopbits=serial.STOPBITS_ONE,
                exclusive=True,
            )
            if self.cancel_event is not None:
                self._serial = CancellablePort(self._serial, self.cancel_event)
            if self._cancelled():
                # Opened only after the caller gave up: close, send nothing.
                self._serial.close()
                self._serial = None
                return False
            # Wait for device to stabilize
            time.sleep(0.1)
            # Clear any pending data
            self._serial.reset_input_buffer()
            self._serial.reset_output_buffer()
            # ---- #259: the caller's own look at the device, before ours ----
            # Runs here and not earlier: the settle and the buffer resets
            # above touch no device state (they clear HOST-side buffers), so
            # the callable gets a stabilised port and a clean buffer. Runs
            # here and not later because the next statement is the first byte
            # this library puts on the wire.
            #
            # ⚠ THE CALLABLE MAY WRITE, and that is not a contradiction.
            # `*IDN?` is a write. What this guarantees is that the LIBRARY
            # writes nothing on its own behalf until the caller has decided;
            # the caller's own verification bytes are the whole point.
            #
            # It is handed `self._serial` POST-WRAP, i.e. the same object the
            # library will use. With cancel_event set that is a
            # CancellablePort, so a verify that stalls is still cancellable
            # rather than defeating the one lever that stops an abandoned
            # probe.
            if self.verify is not None:
                try:
                    verdict = self.verify(self._serial)
                except BaseException as verify_exc:   # noqa: BLE001
                    # CANCEL WINS. If the event was set while the callable
                    # ran, its next port operation raised PortCancelled, and
                    # that is a cancellation rather than a judgement about
                    # the device — report it as the cancel branch does, with
                    # no error, because the caller asked for this.
                    if self._cancelled():
                        return self._refuse_open(None)
                    # Otherwise the callable's own exception is preserved
                    # EXACTLY, not wrapped: _connect() re-raises
                    # last_open_error, so the caller gets what its own code
                    # raised. Deliberately NOT allowed to reach the
                    # `except (SerialException, OSError)` below, which would
                    # turn a considered refusal into a port-open failure.
                    return self._refuse_open(verify_exc)
                # Checked again after a CLEAN return, too: the callable may
                # have finished just as the caller gave up, and a truthy
                # verdict must not authorise a write past a cancellation.
                if self._cancelled():
                    return self._refuse_open(None)
                if not verdict:
                    # Imported here, not at module scope: this file imports
                    # from ..exceptions lazily throughout (see
                    # serial_open_error) to keep the import graph acyclic.
                    from ..exceptions import DeviceVerificationError
                    return self._refuse_open(
                        DeviceVerificationError(self.port))
                if self.probe_session:
                    # #299 review M1: whatever the callable's own query left
                    # unread (the rest of a reply, an echo, a prompt) must
                    # not be heard as a stream by the probe below.
                    try:
                        self._serial.reset_input_buffer()
                    except (serial.SerialException, OSError):
                        pass
            # Disable echo + prompt for the rest of the session.
            # A failed WRITE doesn't abort the connection — the existing
            # response-stripping fallbacks compensate; we just won't
            # get the cleaner binary stream the disable affords.
            # Catch specific I/O exceptions (not bare Exception) so a
            # programmer error inside _send_disable_echo isn't silently
            # swallowed (Qodo PR #55 /improve pass 1 importance 7).
            #
            # ⛔ #262: A DRAIN THAT DOES NOT FINISH FAILS THE OPEN. It is
            # not the tolerable "echo-disable was lost" case above: it means
            # the port is not taking bytes, so every later command would
            # stall the same way. Release the handle and report it, as the
            # other refusals do — never continue into a session on it.
            try:
                # #299: settle a session left running first. The echo
                # setter is answered during a session (fw#1635), so it is
                # skipped only while a USB stream still pours into this
                # port, where nothing written can be confirmed.
                send_echo = True
                if self.probe_session:
                    send_echo = self._settle_running_session()
                if send_echo:
                    self._send_disable_echo()
                else:
                    self.echo_disable_skipped = True
            except _OpenDrainFailed as drain_exc:
                if self._cancelled():
                    return self._refuse_open(None)
                cause = drain_exc.__cause__ or drain_exc
                error = serial_open_error(self.port, cause)
                error.__cause__ = cause
                return self._refuse_open(error)
            except (serial.SerialException, OSError):
                pass
            return True
        except (serial.SerialException, OSError) as e:
            # Return False instead of raising to allow discovery to continue;
            # keep the cause for callers that report it.
            error = serial_open_error(self.port, e)
            error.__cause__ = e
            self.last_open_error = error
            # Close a port that opened before the failure (a cancelled one
            # included), rather than leave its handle behind.
            if self._serial is not None:
                try:
                    self._serial.close()
                except (serial.SerialException, OSError):
                    pass
                self._serial = None
            return False
        except BaseException:
            # #289: anything else -- above all an interrupt (KeyboardInterrupt
            # is not an Exception) -- in the settle, the buffer resets, the
            # SYSTem:ECHO -1 write or its drain. The port was opened with
            # exclusive=True and open() has not returned it to anyone, so
            # unless it is released HERE nothing can release it, and nothing
            # can reopen the path while this frame holds it. Release without
            # writing, then re-raise the exception unchanged: an interrupt is
            # not a port-open failure and is not translated into one.
            self.release()
            self._serial = None
            raise

    # ---- #299: a session someone else left running ------------------------
    #: How long open() listens, before writing anything of its own. What it
    #: hears decides NOTHING about the session (#299 r3): it only marks the
    #: port noisy, so the state reads below need two agreeing replies. The
    #: session itself is read from stream-safe state (see _session_state).
    #: The port is opened with ``exclusive=True``: on Windows the OS refuses
    #: a second opener, so a stream to this port was left behind. On POSIX
    #: that lock is advisory, and a client that opened without it is not
    #: excluded (re-gate #4); two readers then split the stream's bytes, so
    #: such a client is broken by this open() whatever it does next.
    SESSION_PROBE_WINDOW_S = 0.3
    #: After a STOP, read until the port has been quiet this long ...
    SESSION_STOP_QUIET_S = 0.2
    #: ... or this much time has passed (the firmware flushes what it holds).
    SESSION_STOP_CAP_S = 3.0
    #: How long the condition read after a STOP may wait for its reply. STOP
    #: holds the SCPI task up to 500 x 10 ms while the SD manager closes the
    #: file (firmware SCPI_PerformStreamingStop; see devices.py), and only
    #: then is the query answered; 1 s of margin on top (r3 #3).
    SESSION_STOP_CONFIRM_S = 6.0
    #: How many times one state query may be asked while a read is noisy,
    #: and the time all of them may take together (see _read_state).
    SESSION_READ_TRIES = 6
    SESSION_READ_BUDGET_S = 4.0
    #: SYSTem:ERRor? pops after a probe the firmware did not know: its error
    #: queue holds 17 entries (SCPI_ERROR_QUEUE_SIZE), plus the empty reply.
    SESSION_ERROR_POPS = 18
    #: STATus:OPERation:CONDition? bits (firmware wiki, OPER condition table).
    OPER_COND_MEASURING = 1 << 4
    OPER_COND_SD_LOGGING = 1 << 10
    _OPER_COND_QUERY = "STATus:OPERation:CONDition?"
    _STOP_COMMAND = "SYSTem:STReam:STOP"
    #: SYSTem:STReam:INTerface? (0=USB, 1=WiFi, 2=SD, 3=USB+SD). Answered
    #: during a session, and its setter is refused while one runs, so it
    #: names the running session's interface. 0 and 3 stream to USB, i.e.
    #: to this port (see SESSION_PROBE_WINDOW_S on who else could read it).
    _INTERFACE_QUERY = "SYSTem:STReam:INTerface?"
    _USB_INTERFACES = (0, 3)
    _ERROR_QUERY = "SYSTem:ERRor?"

    def _collect(self, cap_s: float, quiet_s: Optional[float] = None,
                 min_s: float = 0.0) -> bytes:
        """Read what arrives for up to ``cap_s``. With ``quiet_s``, stop
        early once nothing has arrived for that long (and ``min_s`` has
        passed). Monotonic deadlines; a read error ends the collection."""
        out = bytearray()
        start = time.monotonic()
        last = start
        while True:
            now = time.monotonic()
            if now - start >= cap_s:
                break
            if (quiet_s is not None and now - start >= min_s
                    and now - last >= quiet_s):
                break
            try:
                pending = self._serial.in_waiting
                if pending:
                    out += self._serial.read(pending)
                    last = time.monotonic()
                    continue
            except (serial.SerialException, OSError):
                break
            time.sleep(0.01)
        return bytes(out)

    def _inband_reader(self, query: str, errq: bool = False) -> "_InBandReader":
        """A reader for the next in-band read, holding what the last one
        could not resolve (a frame or line it cut), so a frame split by
        the read is skipped whole and its tail never glues onto a reply."""
        carry, synced, dirty = self._inband_carry
        reader = _InBandReader(query, synced=synced, dirty=dirty, errq=errq)
        return reader.feed(carry)

    def _inband_done(self, reader: "_InBandReader") -> "_InBandReader":
        reader.finish()
        self._inband_carry = reader.carry()
        return reader

    def _collect_reply(self, query: str, cap_s: float = 1.0,
                       quiet_s: float = 0.15, errq: bool = False
                       ) -> "_InBandReader":
        """Read after ``query`` until a WHOLE line that can answer it has
        arrived and ``quiet_s`` has passed since (whatever else keeps
        arriving: a USB stream never goes quiet), or ``cap_s`` passes. A
        quiet gap before the answer does not end it (re-gate #2), and a
        fragment is not an answer (r3 #0). Returns the finished reader
        (see _InBandReader)."""
        reader = self._inband_reader(query, errq=errq)
        start = time.monotonic()
        done_at = time.monotonic() if reader.answered() else None
        while True:
            now = time.monotonic()
            if now - start >= cap_s:
                break
            if done_at is not None and now - done_at >= quiet_s:
                break
            try:
                pending = self._serial.in_waiting
                if pending:
                    reader.feed(self._serial.read(pending))
                    if done_at is None and reader.answered():
                        done_at = time.monotonic()
                    continue
            except (serial.SerialException, OSError):
                break
            time.sleep(0.01)
        return self._inband_done(reader)

    #: A whole identity line: ``DAQiFi`` and at least three more non-empty
    #: printable fields (model, serial, version).
    _IDN_LINE = re.compile(r"^(DAQiFi(?:,[\x20-\x2b\x2d-\x7e]+){3,})$",
                           re.IGNORECASE)

    def query_identity_in_stream(self, cap_s: float = 3.0) -> Optional[str]:
        """``*IDN?`` on a port a USB stream is still pouring into: write it,
        then read until a whole identity line arrives or ``cap_s`` passes.
        Returns that line, or None. The read is frame-aware (see
        _InBandReader): bytes inside a stream frame, text or binary, are
        never taken for the identity (re-gate #5, r3 #6, r5)."""
        if not self.is_open():
            raise RuntimeError("Serial port not open")
        self._serial.write(b"*IDN?\r\n")
        reader = self._inband_reader("*IDN?")
        start = time.monotonic()
        found = None
        while found is None and time.monotonic() - start < cap_s:
            pending = self._serial.in_waiting
            if pending:
                reader.feed(self._serial.read(pending))
                found = self._identity_in(reader.fresh_lines())
                continue
            time.sleep(0.01)
        self._inband_done(reader)
        return found

    def _identity_in(self, lines: List[str]) -> Optional[str]:
        """The first identity line among whole lines of clean text."""
        for line in lines:
            m = self._IDN_LINE.match(line)
            if m:
                return m.group(1).strip()
        return None

    def _write_line(self, command: str) -> None:
        """Write one command and wait, bounded, for it to leave (#262). A
        write that fails, a timeout included, fails the open too (#299
        review L2, re-gate #3): how much of the command landed is
        unknowable, and open() must not report a settled session it never
        confirmed."""
        try:
            self._serial.write((command + "\r\n").encode("ascii"))
        except (serial.SerialException, OSError) as exc:
            # Any write failure, not only a timeout (re-gate #3).
            raise _OpenDrainFailed(str(exc)) from exc
        try:
            self._drain_bounded(self.open_drain_timeout)
        except OSError as exc:
            raise _OpenDrainFailed(str(exc)) from exc

    def _stop_and_drain(self) -> None:
        """Send the stream-safe STOP, then read until the stream's tail has
        drained, and clear what is left so it cannot reach the next reply."""
        self._write_line(self._STOP_COMMAND)
        self._collect(self.SESSION_STOP_CAP_S, quiet_s=self.SESSION_STOP_QUIET_S,
                      min_s=0.1)
        try:
            self._serial.reset_input_buffer()
        except (serial.SerialException, OSError):
            pass
        # The port was drained quiet and cleared: the next byte starts a
        # whole write.
        self._inband_carry = (b"", True, False)

    def _read_state(self, query: str, hi: int, noisy: bool,
                    budget_s: Optional[float] = None,
                    cap_s: float = 1.0):
        """Ask the stream-safe ``query`` -> (value, noisy, refused).

        THE in-band read (#299). A USB stream to this port may be pouring
        in, so the reply is looked for, never assumed. The bytes are walked
        as stream frames (see _InBandReader, r5):

        - complete frames are skipped; only a WHOLE line of a clean text
          run counts, and only an integer in 0..``hi`` that is the whole
          line, so a frame's last bytes never glue onto the reply;
        - a CLEAN read (nothing but the reply, its echo and a prompt) gives
          its one value;
        - a NOISY read (frames or any other foreign bytes, or ``noisy``
          already, i.e. bytes were heard before any query) is never trusted
          alone: the query is asked again, and the value is taken only when
          two reads in a row each hold exactly one candidate and they agree;
        - a SCPI error line (firmware without the query) is ``refused``,
          clean read or noisy, and the caller pops the error it queued (r3
          #4, r5);
        - no reply at all on a quiet port is asked once: there is nothing
          to retry for.

        Bounded by SESSION_READ_TRIES and ``budget_s``; a reply that cannot
        be read gives None, which means UNKNOWN, never "no session". Bytes
        decide only whether to ask again."""
        budget = self.SESSION_READ_BUDGET_S if budget_s is None else budget_s
        deadline = time.monotonic() + budget
        prev = None
        for _ in range(self.SESSION_READ_TRIES):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            self._write_line(query)
            reader = self._collect_reply(query, cap_s=min(cap_s, remaining))
            foreign = reader.foreign
            noisy = noisy or foreign
            values = {v for v in reader.candidates() if 0 <= v <= hi}
            if not values:
                if reader.has_error_line():
                    return None, noisy, True
                if not foreign:
                    return None, noisy, False      # unanswered, quiet port
                prev = None
                continue
            value = values.pop() if len(values) == 1 else None
            if value is not None and not noisy:
                return value, noisy, False
            if value is not None and value == prev:
                return value, noisy, False
            prev = value
        return None, noisy, False

    def _drain_probe_errors(self) -> None:
        """Pop what a refused probe queued, until the queue reads empty, so
        the next caller's SYSTem:ERRor? sees only its own errors (r3 #4).
        Read in-band like the state, so it works while a stream pours in.
        Bounded by SESSION_ERROR_POPS; a reply that does not parse ends it."""
        for _ in range(self.SESSION_ERROR_POPS):
            self._write_line(self._ERROR_QUERY)
            reader = self._collect_reply(self._ERROR_QUERY, errq=True)
            reply = find_system_error_reply(reader.lines)
            if reply is None or reply.startswith("0,"):
                return

    def _session_state(self, noisy: bool, after_stop: bool = False):
        """(cond, streaming_here, noisy) from the stream-safe queries only.

        ``streaming_here`` is True when STATus:OPERation:CONDition? has bit 4
        (measuring) and SYSTem:STReam:INTerface? is USB or USB+SD, False
        when either says otherwise, None when either cannot be read."""
        if after_stop:
            cond, noisy, refused = self._read_state(
                self._OPER_COND_QUERY, 0xFFFF, noisy,
                budget_s=self.SESSION_STOP_CONFIRM_S,
                cap_s=self.SESSION_STOP_CONFIRM_S)
        else:
            cond, noisy, refused = self._read_state(
                self._OPER_COND_QUERY, 0xFFFF, noisy)
        if refused:
            self._drain_probe_errors()
        if cond is None:
            return None, None, noisy
        if not cond & self.OPER_COND_MEASURING:
            return cond, False, noisy
        iface, noisy, refused = self._read_state(
            self._INTERFACE_QUERY, 3, noisy)
        if refused:
            self._drain_probe_errors()
        if iface is None:
            return cond, None, noisy
        return cond, iface in self._USB_INTERFACES, noisy

    def _settle_running_session(self) -> bool:
        """Find a session left running, stop it if ``stop_running`` says
        to, and record what was found. Returns whether open() should send
        the echo setter: always, except while a USB stream may still pour
        into this port (the setter is answered during a session since
        fw#1635, so an SD-only recording does not stop it).

        No byte content ever decides a STOP (#299 r3). What decides it is
        stream-safe state only (see _session_state): bit 4 (measuring) with
        SYSTem:STReam:INTerface? at USB or USB+SD is a stream to this port.

        1. Listen SESSION_PROBE_WINDOW_S, and once more if anything
           arrived. What was heard only makes the reads below noisy, so a
           value needs two agreeing reads (see _read_state).
        2. Read the state. UNKNOWN (unreadable) is never "no session".
        3. Stop when ``stop_running`` is True, or when it is None and the
           state says a stream to this port. Unknown state is stopped only
           by an explicit True. After a stop the state is read again, the
           condition waiting out the firmware's SD close (r3 #3), and
           ``streaming_here`` comes from that read, never from the earlier
           one or from bytes (r3 #5).
        """
        heard = self._collect(self.SESSION_PROBE_WINDOW_S)
        if heard:
            heard += self._collect(self.SESSION_PROBE_WINDOW_S)
        self.session_bytes_at_open = len(heard)
        # What was heard began wherever the port's buffer did, maybe inside
        # a frame, so its first line is not whole; only its unresolved end
        # matters, carried into the first read, so only its last bytes are
        # walked. Nothing heard: the next byte starts a whole write.
        self._inband_carry = (b"", not heard, False)
        if heard:
            self._inband_done(self._inband_reader("").feed(
                heard[-2 * _CARRY_CAP:]))
        session_bits = self.OPER_COND_MEASURING | self.OPER_COND_SD_LOGGING
        # Asked even when stop_running is True, so that
        # session_stopped_at_open can say whether a session was there to
        # stop (re-gate #7).
        cond, streaming_here, noisy = self._session_state(bool(heard))
        found = cond is not None and bool(cond & session_bits)
        stop = self.stop_running is True or (
            self.stop_running is None and streaming_here is True)
        if stop:
            self._stop_and_drain()
            # What was read before the stop no longer describes the board.
            cond, streaming_here, noisy = self._session_state(
                False, after_stop=True)
        active = None if cond is None else bool(cond & session_bits)
        # Only a session that was there, and is confirmed gone (re-gate #7).
        self.session_stopped_at_open = bool(stop and found and active is False)
        self.session_condition_at_open = cond
        self.session_active_at_open = active
        self.session_streaming_here_at_open = streaming_here
        # Replies on this port cannot be read plainly: a stream to it, or an
        # unknown state on a port that is not quiet.
        pouring = streaming_here is True or (streaming_here is None and noisy)
        self.session_stream_pouring_at_open = pouring
        return not pouring

    def stop_running_session(self) -> Optional[int]:
        """Stop whatever session the board is running, whoever started it,
        then read STATus:OPERation:CONDition? (waiting out the firmware's SD
        close, r3 #3), disable the echo once it confirms the board is idle
        (open() skipped that if a stream was kept pouring into this port),
        and return that condition (None when it cannot be read). A failure
        of the echo setter is recorded in ``last_echo_error`` and does not
        hide the confirmed stop (r3 #7). Raises RuntimeError when the port
        is not open."""
        if not self.is_open():
            raise RuntimeError("Serial port not open")
        self._stop_and_drain()
        cond, _, _ = self._session_state(False, after_stop=True)
        # Only once the board confirms it is idle (review L4): firmware
        # between fw#1353 and fw#1635 refused the setter mid-session.
        if cond is not None and not cond & (self.OPER_COND_MEASURING
                                            | self.OPER_COND_SD_LOGGING):
            try:
                self._send_disable_echo()
                self.echo_disable_skipped = False
                self.last_echo_error = None
            except (serial.SerialException, OSError) as exc:
                # The stop is confirmed whatever the echo does; close()
                # keeps skipping its restore, as for a skipped setter.
                self.last_echo_error = exc
        return cond

    def _send_disable_echo(self) -> None:
        """Send ``SYSTem:ECHO -1`` raw, bypassing send_command's
        echo-strip path so the response (if any) is discarded.

        Kept private + bare-bones because at open() time the device
        may still be in the slow USB-CDC settling window where
        send_command's read-loop would burn the full timeout.

        Drain strategy (Qodo PR #55 review #1): after the initial 100ms
        settle, poll in_waiting in a short loop and read whatever's
        there until the buffer stays empty for two consecutive polls
        OR a 500ms deadline elapses. Then call reset_input_buffer()
        as belt-and-suspenders so a discovery flow's *IDN? right
        after open() can't pick up stale echo bytes.
        """
        if self._serial is None or not self._serial.is_open:
            return
        # Use \r\n to match ScpiMessage.get_bytes() — the canonical
        # wire format. send_command() uses bare \r for legacy
        # compatibility but new writes should use the canonical form
        # (Qodo PR #55 /improve pass 4 importance 7).
        self._serial.write(b"SYSTem:ECHO -1\r\n")
        # #262: bounded, and NO flush(). flush() is tcdrain() on POSIX and
        # takes no timeout, so it hung connect() forever on a port that had
        # stopped draining; see _drain_bounded. Its failure is re-raised as
        # _OpenDrainFailed so open() can tell it from a failed write.
        # PortCancelled is included because the poll, unlike the one flush()
        # call it replaces, re-checks a CancellablePort on every iteration:
        # a cancel mid-drain must reach open()'s cancel handling, not be
        # swallowed as a lost echo-disable and reported as a good open.
        # ANY failure of the drain fails the open, not only the timeout: an
        # out_waiting poll on a port that went away mid-open raises
        # OSError(EIO) or a SerialException, and leaving those to open()'s
        # tolerant write handler returned True on a dead port with the handle
        # still held (#262 r1). Only the WRITE above stays tolerated.
        # OSError covers all of them: in pyserial 3.5 SerialException (and so
        # SerialTimeoutException and PortCancelled) derives from IOError.
        try:
            self._drain_bounded(self.open_drain_timeout)
        except OSError as exc:
            raise _OpenDrainFailed(str(exc)) from exc
        time.sleep(0.1)
        # Drain loop — bytes can arrive after the initial settle if the
        # firmware is still flushing the echo from the disable command
        # itself. Stable-empty for 2 consecutive polls (or 500 ms total)
        # before stopping.
        # Monotonic clock for the deadline so a system clock adjustment
        # doesn't make the loop run forever or terminate immediately
        # (Qodo PR #55 /improve pass 5 importance 6).
        deadline = time.monotonic() + 0.5
        empty_polls = 0
        while time.monotonic() < deadline and empty_polls < 2:
            try:
                pending = self._serial.in_waiting
            except (serial.SerialException, OSError):
                break
            if pending:
                try:
                    self._serial.read(pending)
                except (serial.SerialException, OSError):
                    break
                empty_polls = 0
            else:
                empty_polls += 1
            time.sleep(0.02)
        # Belt-and-suspenders: explicit input-buffer reset so any
        # bytes still in flight when we stopped polling don't bleed
        # into the next caller's read (e.g. discovery's *IDN?).
        try:
            if hasattr(self._serial, "reset_input_buffer"):
                self._serial.reset_input_buffer()
        except (serial.SerialException, OSError):
            pass

    def _drain_bounded(self, deadline_s: float) -> None:
        """Wait, BOUNDED, for the OS output queue to empty. No ``flush()``.

        Raises ``serial.SerialTimeoutException`` if it does not empty in
        time. close() records that and still releases the handle (#259);
        open() releases the handle and fails the open (#262).

        ⛔ THE BOUND GOES WHERE THE UNBOUNDED WAIT IS. ``write_timeout`` does
        not govern ``flush()`` on either backend — pyserial 3.5 polls
        ``out_waiting`` with no deadline on Windows and calls ``tcdrain()``
        on POSIX — so lowering it could never have bounded this.

        ⛔⛔ AND NOTHING UNBOUNDED MAY SIT BETWEEN THE DRAIN AND THE RELEASE,
        which is where an earlier version of this function went wrong. It
        polled ``out_waiting`` to zero and THEN called ``flush()``, with a
        comment claiming that zero pending bytes made the flush safe. **That
        claim is false.** ``out_waiting`` is the OS queue count;
        ``tcdrain()`` waits for the HARDWARE TRANSMITTER, and Linux's
        usb-serial (``generic.c``) keeps those two separate. On an FTDI
        adapter with RTS/CTS where CTS is deasserted, the bytes sit in the
        adapter's FIFO, ``out_waiting`` reads 0, and ``tcdrain()`` blocks
        forever — so ``close_drain_timeout`` never fired, the handle was
        never released and ``last_close_error`` stayed None. Exactly the
        defect this function exists to remove, one layer down (#259 r1).

        So the poll IS the drain, and there is no flush. ⚠ What that
        honestly costs: when this returns, the OS queue is empty, but bytes
        may still be in the adapter's FIFO or the UART shift register. There
        is no bounded way to wait for those — ``tcdrain()`` takes no timeout
        — and the alternative is a call that can never return. For close()'s
        purpose (a courtesy ``SYSTem:ECHO 1`` on the way out) an unbounded
        wait is the worse trade. For open()'s ``SYSTem:ECHO -1`` it is too:
        bytes still in the adapter go out ahead of the next command anyway,
        and open()'s own settle-and-drain reads whatever echo they produce.

        A port that exposes no ``out_waiting`` cannot be bounded at all, and
        that is reported by raising rather than by falling through to an
        unbounded ``flush()``: silently taking the unbounded wait again
        would be the fail-open.

        The poll itself is drain_output_bounded() (#263), shared with every
        other send path.
        """
        drain_output_bounded(self._serial, deadline_s)

    def close(self) -> bool:
        """Close the serial connection. True if it closed cleanly.

        Restores echo to terminal-friendly defaults (SYSTem:ECHO 1) before
        closing so a human opening the port in a serial terminal afterward
        sees the prompt.

        ⛔ #259: THE DRAIN IS BOUNDED, AND THIS STILL DOES NOT RAISE. The
        flush used to be unbounded, so a device that stopped draining hung
        disconnect() indefinitely. It is bounded now — but making close()
        raise would trade a hang for a different defect: a dying device
        turning a FINISHED session into a teardown traceback, after the work
        is done and before the caller can report its result. That is the
        shape this change exists to remove, not to relocate.

        So the outcome is: **the handle is ALWAYS released, and the failure
        is always observable.** A drain that expires sets
        ``last_close_error`` and makes this return False; the port is closed
        either way. Silence is the one thing it does not do — returning
        normally after a failed drain would be a verified-false reported as
        success.

        ⚠ WHAT "DRAINED" MEANS HERE, stated rather than implied: the OS
        output queue emptied. It does NOT mean the bytes left the hardware.
        There is no ``flush()`` on this path at all — see _drain_bounded for
        why ``tcdrain()`` cannot be bounded and what an earlier version got
        wrong by calling it once ``out_waiting`` hit zero. Bytes may remain
        in a USB adapter's FIFO when this returns True.
        """
        self.last_close_error = None
        if not (self._serial and self._serial.is_open):
            return True
        clean = True
        if self.echo_disable_skipped:
            # open() never disabled the echo (a stream was kept pouring into
            # this port), so there is nothing to restore (re-gate #6).
            self._serial.close()
            return clean
        try:
            # Refused by CancellablePort once the caller has given up.
            self._serial.write(b"SYSTem:ECHO 1\r\n")
            self._drain_bounded(self.close_drain_timeout)
            time.sleep(0.05)
        except (serial.SerialException, OSError) as exc:
            # Best-effort on the wire; the underlying port may already be
            # gone. But RECORDED, not swallowed.
            self.last_close_error = exc
            clean = False
        self._serial.close()
        return clean

    def is_open(self) -> bool:
        """Check if serial connection is open"""
        return self._serial is not None and self._serial.is_open

    def send_command(self, command: str, delay: float = 0.1) -> str:
        """
        Send SCPI command and read response.

        Args:
            command: SCPI command string (without terminator)
            delay: Delay in seconds before reading response

        Returns:
            Response string (stripped of whitespace)

        Raises:
            RuntimeError: If serial port not open or communication fails
        """
        if not self.is_open():
            raise RuntimeError("Serial port not open")

        try:
            # Send command with CR terminator
            cmd_bytes = (command + "\r").encode('ascii')
            self._serial.write(cmd_bytes)
            # #263: bounded, no flush(). A stall raises SerialTimeoutException,
            # which the handler below reports as a RuntimeError.
            self._drain_bounded(self.send_drain_timeout)

            # Wait for device to process
            time.sleep(delay)

            # Read all available data
            response = b""
            start_time = time.time()

            while (time.time() - start_time) < self.timeout:
                if self._serial.in_waiting > 0:
                    chunk = self._serial.read(self._serial.in_waiting)
                    response += chunk
                    # Give a bit more time for any trailing data
                    time.sleep(0.05)
                    # If nothing more comes, we're done
                    if self._serial.in_waiting == 0:
                        break
                else:
                    # No data yet, wait a bit
                    time.sleep(0.01)

            # Decode and clean response
            response_str = response.decode('ascii', errors='ignore')

            # Remove echoed command if present
            if command in response_str:
                response_str = response_str.replace(command, "")

            # Remove DAQIFI> prompt if present
            response_str = response_str.replace("DAQIFI>", "")

            # Clean up whitespace and control characters
            response_str = response_str.strip()

            return response_str

        except (serial.SerialException, OSError) as e:
            raise RuntimeError(f"Serial communication error: {e}")

    def send_query(self, query: str, delay: float = 0.1) -> str:
        """
        Send SCPI query (command ending with '?') and return response.

        Args:
            query: SCPI query string (should end with '?')
            delay: Delay in seconds before reading response

        Returns:
            Response value (stripped of whitespace and quotes)
        """
        response = self.send_command(query, delay)
        # Remove any surrounding quotes from response
        response = response.strip('"').strip("'")
        return response

    def query_binary(
        self,
        query: str,
        timeout: float = 2.0,
        idle_settle: float = 0.1,
    ) -> bytes:
        """Send a SCPI query and return the raw response bytes.

        Use this for protobuf-typed queries (e.g. ``SYSTem:SYSInfoPB?``)
        where the device replies with binary that must NOT be ASCII-
        decoded or whitespace-stripped. Reads until either ``timeout``
        seconds elapse OR the device stops sending bytes for
        ``idle_settle`` seconds (whichever comes first).

        Resets the input buffer before writing so stale bytes from a
        prior text query can't bleed into the binary response.

        Args:
            query: SCPI query string (without terminator)
            timeout: Total deadline in seconds.
            idle_settle: Stop early after this many seconds of no
                inbound bytes once at least one byte has arrived.

        Returns:
            Raw response bytes (may be empty if the device didn't
            reply within ``timeout``).

        Raises:
            RuntimeError: If serial port not open or I/O fails.
        """
        if not self.is_open():
            raise RuntimeError("Serial port not open")
        if timeout <= 0:
            raise ValueError(f"timeout must be > 0 (got {timeout!r})")
        if idle_settle < 0:
            raise ValueError(f"idle_settle must be >= 0 (got {idle_settle!r})")

        # Cache the serial handle in a local so a concurrent close()
        # mid-call can't trip an AttributeError on ``self._serial`` —
        # we either hold a valid reference for the whole call or we
        # already failed the is_open() guard above.
        ser = self._serial
        if ser is None:
            # Defensive — close() could have nulled _serial between
            # the is_open() check above and this read. Surface the
            # same error the guard would have.
            raise RuntimeError("Serial port not open")

        # Force non-blocking reads for the duration so a single
        # ``read(pending)`` cannot exceed our wall-clock deadline by
        # falling back to the port's pre-configured ``timeout``.
        # Restored in ``finally`` so callers see no side-effect on
        # subsequent ``send_command`` reads. ``None`` (blocking) is
        # a legitimate prior value, so use a separate ``timeout_changed``
        # flag rather than ``prev is not None`` to decide whether to
        # restore — otherwise a port left in blocking mode by the
        # caller would silently flip to non-blocking.
        prev_serial_timeout = getattr(ser, "timeout", None)
        timeout_changed = False
        try:
            try:
                ser.timeout = 0
                timeout_changed = True
            except (serial.SerialException, OSError, ValueError, AttributeError):
                # Some pyserial backends don't support runtime
                # mutation; fall back to relying on `in_waiting`
                # being accurate (the loop already gates on it).
                pass
            try:
                ser.reset_input_buffer()
                # Use \r\n to match ScpiMessage.get_bytes() — the canonical
                # wire format. send_command() uses bare \r for legacy
                # compatibility but binary queries expect the canonical form.
                ser.write((query + "\r\n").encode("ascii"))
                # #263: bounded, no flush(); a stall is reported as the
                # RuntimeError below.
                drain_output_bounded(ser, self.send_drain_timeout)

                received = bytearray()
                deadline = time.monotonic() + timeout
                last_byte_time: Optional[float] = None
                while time.monotonic() < deadline:
                    pending = ser.in_waiting
                    if pending:
                        chunk = ser.read(pending)
                        if chunk:
                            received.extend(chunk)
                            last_byte_time = time.monotonic()
                            # Got bytes — try to drain more before checking
                            # idle-settle so a multi-chunk reply doesn't
                            # break out of the loop on the first quiet poll.
                            continue
                    # No bytes this iteration (either ``pending == 0`` or
                    # ``read()`` returned empty even though in_waiting was
                    # non-zero — a corner case some pyserial backends hit
                    # under USB CDC contention). Check the idle-settle
                    # early-exit condition uniformly here.
                    #
                    # ``idle_settle == 0`` disables the early-exit entirely;
                    # the loop then waits for the full timeout (useful when
                    # the caller wants to keep accumulating bytes that may
                    # come in bursts longer than 100ms).
                    if (
                        received
                        and idle_settle > 0
                        and last_byte_time is not None
                        and (time.monotonic() - last_byte_time) >= idle_settle
                    ):
                        break
                    time.sleep(0.01)
                return bytes(received)
            except (serial.SerialException, OSError) as e:
                raise RuntimeError(f"Serial communication error: {e}")
        finally:
            if timeout_changed:
                try:
                    ser.timeout = prev_serial_timeout
                except (serial.SerialException, OSError, ValueError, AttributeError):
                    pass

    def send_set(self, command: str, value, delay: float = 0.1) -> bool:
        """
        Send SCPI set command with value.

        Args:
            command: SCPI command string (without value)
            value: Value to set
            delay: Delay in seconds before reading response

        Returns:
            True if command succeeded (no error), False otherwise
        """
        # Delegate to send_set_with_error; collapse to legacy bool return.
        success, _err = self.send_set_with_error(command, value, delay)
        return success

    def send_set_with_error(
        self, command: str, value, delay: float = 0.1
    ) -> tuple[bool, str]:
        """Send SCPI set command and return (success, raw_error_response).

        Each ``SYST:ERR?`` query advances the device's error queue, so a
        caller that needs to inspect the error after a failed set MUST
        use the response captured here — re-querying would read the next
        queue entry and likely see ``0,"No error"``, silently swallowing
        the real failure (closes Qodo PR #53 review #1).

        Returns:
            ``(success, error_response)`` where ``success`` is True iff
            the response contained ``"No error"`` (legacy semantics) and
            ``error_response`` is the raw ``SYST:ERR?`` reply for callers
            that want to parse code + description.
        """
        # Format value based on type
        if isinstance(value, str):
            cmd = f"{command} {value}"
        elif isinstance(value, bool):
            cmd = f"{command} {1 if value else 0}"
        elif isinstance(value, (int, float)):
            cmd = f"{command} {value}"
        else:
            cmd = f"{command} {str(value)}"

        return self.send_command_with_error(cmd, delay)

    def send_command_with_error(
        self, command: str, delay: float = 0.1
    ) -> tuple[bool, str]:
        """Send a fully-formed SCPI command and return (success, raw_error).

        Same atomic error-capture semantics as :meth:`send_set_with_error`
        but accepts a complete command string — lets callers pass the
        output of a ``scpi_commands`` factory directly without splitting
        the base command from the value.

        ``success`` is True only when the SYST:ERR? response parses to
        SCPI code 0. The earlier loose substring check (``"No error" in
        error``) misclassified responses like ``120,"No error in stream"``
        as success because the substring matched the descriptive text
        even though the numeric code was non-zero. Surfaced by Qodo
        /agentic_review pass 1 on PR #105.
        """
        self.send_command(command, delay)
        error = self.send_query("SYSTem:ERRor?", 0.1)
        # Parse the leading numeric code; only code==0 is success. A
        # missing / unparseable code is NOT success — the caller should
        # see the raw response in error_response and decide.
        success = False
        raw = (error or "").strip()
        if raw:
            code_str, _, _ = raw.partition(",")
            try:
                success = int(code_str.strip()) == 0
            except ValueError:
                success = False
        return (success, error)

    def drain_errors(
        self, max_iterations: int = 256, empty_budget: int = 3
    ) -> list[str]:
        """Pop ``SYST:ERR?`` until the queue reports ``"No error"``,
        ``empty_budget`` consecutive empty/unparseable replies arrive,
        or ``max_iterations`` is hit. Returns the popped errors.

        Closes Gap 2 of daqifi/daqifi-python-core#22: the prior
        ``clear_errors()`` discarded errors silently and capped at 10.
        On a device exercised by another session (or one that's
        crashed mid-stream) >10 errors can be queued — observed in
        the wild, ~12 errors had to drain before
        ``SYSTem:STReam:START`` would succeed.

        ``empty_budget`` (default 3) is the **fail-fast** escape
        hatch surfaced by Qodo PR #62 review #1: if the device
        intermittently returns empty replies (USB CDC timeout, no
        bytes within the read window), the prior unconditional
        ``max_iterations`` cap could stall a caller for ~25s
        (256 × 0.1s send_query delay) waiting for a response that
        never comes. Bailing after N consecutive unproductive reads
        bounds the worst case at ~0.3s while still draining all
        errors when the device IS responsive.

        Indeterminate-state signal — if we exit via empty_budget
        OR max_iterations WITHOUT seeing ``0,"No error"``, append
        a synthetic ``DRAIN_INCONCLUSIVE`` sentinel so callers
        can detect "queue not confirmed clean" instead of treating
        empty `popped` as success. Mirrors the conftest.py pattern
        used by the integration error_drainer (Qodo PR #64 review
        finding 1).

        Reply parsing is strict — uses :func:`scpi.parse_system_error`
        to require the canonical ``<int>,"<msg>"`` shape, and the
        no-error check matches ONLY ``code == 0 AND
        description == "No error"`` (case/whitespace tolerant).
        Loose substring checks against ``"No error"`` would falsely
        terminate on payloads like ``120,"No error in stream"``
        (Qodo PR #64 review finding 3).
        """
        from .scpi import parse_system_error

        popped: list[str] = []
        consecutive_empty = 0
        saw_no_error = False
        for _ in range(max_iterations):
            error = self.send_query("SYSTem:ERRor?", 0.05)
            stripped = error.strip() if error else ""
            if not stripped:
                consecutive_empty += 1
                if consecutive_empty >= empty_budget:
                    break
                continue
            # Strict shape check: parse_system_error returns
            # (0, "No error") for unrecognized/malformed input, so
            # we can't trust its return alone — re-validate the raw
            # shape (numeric code + comma + payload) before parsing.
            code_str, sep, _ = stripped.partition(",")
            if not sep:
                # No comma — definitely not a SCPI error reply.
                consecutive_empty += 1
                if consecutive_empty >= empty_budget:
                    break
                continue
            try:
                int(code_str.strip())
            except ValueError:
                # Code field isn't an int — likely echo collision.
                consecutive_empty += 1
                if consecutive_empty >= empty_budget:
                    break
                continue
            code, desc = parse_system_error(stripped)
            if code == 0 and desc.strip().lower() == "no error":
                saw_no_error = True
                break
            consecutive_empty = 0
            popped.append(stripped)
        if not saw_no_error:
            # Format the sentinel as a parseable SCPI error so callers
            # who pipe popped entries through scpi.parse_system_error
            # see a non-zero code. `99999` is clearly outside SCPI's
            # standard error range (-100 to -899 negative, 1-32767
            # positive device-specific) so it can't collide with any
            # real device error code — callers branching on numeric
            # code can safely treat it as the synthetic sentinel.
            # (Surfaced via Qodo /improve pass 6 on PR #101 (silent-
            # miss when the sentinel was unparseable as int); the
            # follow-up Qodo /agentic_review pass 7 caught a -100
            # collision with the standard "Command error" code, hence
            # the move to 99999. Same fix applied to the parallel
            # DaqifiDevice.drain_errors there.)
            popped.append(
                '99999,"DRAIN_INCONCLUSIVE: did not observe 0,\\"No '
                'error\\" before giving up"'
            )
        return popped

    def clear_errors(self) -> None:
        """Backwards-compatible shim — discards drained errors.

        Prefer :meth:`drain_errors` for new code so the popped error
        list is available for logging/raising.
        """
        self.drain_errors()

    def reset(self):
        """Send *RST command to reset device"""
        self.send_command("*RST", delay=0.5)
        self.clear_errors()

    def __enter__(self):
        """Context manager entry"""
        self.open()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit"""
        self.close()
