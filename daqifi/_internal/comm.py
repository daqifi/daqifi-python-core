"""
Internal serial communication layer for DAQiFi Nyquist devices.

This module provides low-level SCPI command interface over serial port.
Not intended for direct use - use the public API instead.
"""

import errno
import logging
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

_log = logging.getLogger(__name__)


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


#: A SCPI error reply in the negative-code form: ``-113``,
#: ``-113,"Undefined header"`` or, unquoted, ``-113,Undefined header`` (the
#: form scpi.find_system_error_reply also accepts; r8 #9). The
#: ``**ERROR``/``ERROR`` forms are the ones scpi.contains_scpi_error
#: recognises.
_SCPI_ERROR_LINE = re.compile(r'^-\d+(\s*,.*)?$')
#: A SYSTem:ERRor? reply, ``0,"No error"`` or ``-113,"Undefined header"``.
_ERROR_QUEUE_LINE = re.compile(r'^[+-]?\d+\s*,')
#: Bytes a SCPI reply window may hold: printable ASCII, tab, CR and LF.
_TEXT_BYTES = frozenset(range(0x20, 0x7f)) | {0x09, 0x0a, 0x0d}
#: The console prompt, in any case (firmware variants print ``DAQiFi>``
#: and ``daqifi>``; scpi.find_system_error_reply strips it the same way).
_PROMPT = "DAQIFI>"
#: The most of an unterminated line kept outside a query window.
_UNASKED_KEEP = 4096


def _strip_prompt(line: str) -> str:
    """``line`` without blanks and without any leading prompt."""
    line = line.strip(" \t")
    while line.upper().startswith(_PROMPT):
        line = line[len(_PROMPT):].strip(" \t")
    return line


def _reply_parts(raw: Any, query: str):
    """(whole lines, tail) of ``raw``: the lines a line break ended, with
    the echoed ``query`` and any prompt removed (empty ones dropped), and
    the unterminated rest. Only a whole line is ever classified: a fragment
    (``1`` of ``1024``, half an echo) is not a reply yet (r3 #0). Pure."""
    if isinstance(raw, (bytes, bytearray)):
        raw = bytes(raw).decode("latin-1")
    text = (raw or "").replace(query, "\n")
    pieces = re.split(r"\r\n|\r|\n", text)
    lines = [p for p in (_strip_prompt(x) for x in pieces[:-1]) if p]
    return lines, _strip_prompt(pieces[-1])


def _is_error_line(line: str) -> bool:
    """A SCPI error reply in any form the library recognises (r3 #1)."""
    return contains_scpi_error([line]) or bool(_SCPI_ERROR_LINE.match(line))


def reply_has_error(reply: str) -> bool:
    """Whether any line of a plain reply is a SCPI error, in any form
    _is_error_line recognises (#299 r8 #8)."""
    return any(_is_error_line(_strip_prompt(line.strip()))
               for line in reply.splitlines())


def _is_int_line(line: str) -> bool:
    """A line that is only an integer: ASCII digits, nothing else."""
    return line.isascii() and line.isdigit()


def identity_line(line: str) -> Optional[str]:
    """``line`` when it is a whole ``*IDN?`` reply, else None: printable
    ASCII, ``DAQiFi`` (any case) and at least three more fields (model,
    serial, version), none of them blank. A stream sample (a CSV row, a
    protobuf frame) is never taken for it (#299 re-gate #5, r5 #3). Pure."""
    line = _strip_prompt(line)
    if not line.isascii() or not all(0x20 <= ord(c) < 0x7f for c in line):
        return None
    parts = line.split(",")
    if parts[0].upper() != "DAQIFI" or len(parts) < 4:
        return None
    if not all(p.strip() for p in parts[1:]):
        return None
    return line


def find_identity_line(text: Any, terminated: bool = False
                       ) -> Optional[str]:
    """The first whole identity line (see identity_line) in ``text``. With
    ``terminated``, only a line whose terminator was received counts: an
    unterminated end may be a fragment (``...,01-`` of ``...,01-02``: r6
    #5)."""
    if isinstance(text, (bytes, bytearray)):
        text = bytes(text).decode("latin-1")
    lines = re.split(r"\r\n|\r|\n", text or "")
    if terminated:
        lines = lines[:-1]
    for line in lines:
        found = identity_line(line)
        if found is not None:
            return found
    return None


#: What a reply window waits for (see classify_reply_window).
REPLY_INT = "int"
REPLY_ERRQ = "errq"
REPLY_IDN = "idn"
#: The reply to SESSION_STATE_QUERY: one line of SESSION_STATE_REPLY.
REPLY_STATE = "state"

#: #299 r10: the ONE query that judges a session, and the ONE shape its
#: reply may take: one CRLF-terminated line holding the board's identity
#: and its STATus:OPERation:CONDition?, ``DAQiFi,<model>,<serial>,<rev>;
#: <cond>`` with no space after the ``;`` (read on hardware, fw main
#: 91a26cff: USB and TCP, idle and mid-stream). A late reply to any other
#: query, a split tail or an echo cannot have that shape, so it can never
#: be read as the condition. See _classify_state_window.
SESSION_STATE_QUERY = "*IDN?;:STATus:OPERation:CONDition?"
SESSION_STATE_REPLY = re.compile(
    r"DAQiFi,(?P<model>[^,;\r\n]+),(?P<serial>[0-9A-Fa-f]+),"
    r"(?P<rev>[^,;\r\n]+);(?P<cond>\d{1,5})")


def _answers(piece: str, kind: str) -> bool:
    if _is_error_line(piece):
        return True
    if kind == REPLY_INT:
        return _is_int_line(piece)
    if kind == REPLY_STATE:
        return SESSION_STATE_REPLY.fullmatch(piece) is not None
    if kind == REPLY_ERRQ:
        return bool(_ERROR_QUEUE_LINE.match(piece))
    return identity_line(piece) is not None


def classify_reply_window(raw: Any, query: str, kind: str):
    """See _classify_window; the same without the end offset."""
    status, line, _ = _classify_window(raw, query, kind)
    return status, line


def _classify_window(raw: Any, query: str, kind: str):
    """Classify the bytes read since ``query`` was written (#299).

    Returns ``(status, line)``:

    - ``("clean", line)``: every byte up to the end of the reply line is
      the echo of ``query``, a prompt, a blank line or ``line`` itself, the
      reply (an integer for REPLY_INT, a SYSTem:ERRor? reply for
      REPLY_ERRQ, an identity line for REPLY_IDN, or a SCPI error line).
      Bytes after the reply line are outside the window.
    - ``("noisy", None)``: some other byte came first, anywhere in the
      window, even across reads. A noisy window is never parsed.
    - ``("pending", None)``: no reply line yet, and nothing foreign.

    The third value is the offset just past the reply line's terminator
    (0 unless clean). Pure."""
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    raw = bytes(raw or b"")
    if kind == REPLY_STATE:
        return _classify_state_window(raw, query)
    echo = query.upper()
    start = 0
    for m in re.finditer(rb"\r\n|\r|\n", raw):
        chunk = raw[start:m.start()]
        start = m.end()
        if any(b not in _TEXT_BYTES for b in chunk):
            return "noisy", None, 0
        piece = _strip_prompt(chunk.decode("ascii"))
        if not piece or piece.upper() == echo:
            continue
        if _answers(piece, kind):
            return "clean", piece, start
        return "noisy", None, 0
    tail = raw[start:]
    if any(b not in _TEXT_BYTES for b in tail):
        return "noisy", None, 0
    return "pending", None, 0


#: What may follow a REPLY_STATE line: nothing, or an unterminated prompt.
#: A whole ``SYSTem:ERRor?`` reply line. The ``**ERROR`` line that a refused
#: command prints, the echo and the prompt are not one.
_ERROR_REPLY = re.compile(
    rb'(?:^|[\r\n])[ \t]*(?:DAQIFI>[ \t]*)*([+-]?\d+[ \t]*,[ \t]*"[^\r\n]*")[ \t]*\r?\n',
    re.IGNORECASE)

_BARE_PROMPT = re.compile(rb"[ \t]*(?:DAQIFI>[ \t]*)?", re.IGNORECASE)


def _classify_state_window(raw: bytes, query: str):
    """_classify_window for REPLY_STATE, to the bytes read on hardware
    (#299 r10): lines end in CRLF, and before the reply line may come at
    most one exact echo of ``query`` and lines holding only a prompt (a
    leading prompt is removed from any line). Any other complete line, a
    second echo included, is noisy. The reply line fullmatches
    SESSION_STATE_REPLY, or is a SCPI error line (a refusal). What follows
    it is judged by the caller."""
    start = 0
    echoed = False
    while True:
        end = raw.find(b"\r\n", start)
        if end < 0:
            break
        chunk = raw[start:end]
        start = end + 2
        if any(b not in _TEXT_BYTES for b in chunk):
            return "noisy", None, 0
        text = chunk.decode("ascii")
        piece = _strip_prompt(text)
        if piece == query and not echoed:
            echoed = True
            continue
        if not piece and text.strip(" \t"):
            continue                       # a prompt alone
        if SESSION_STATE_REPLY.fullmatch(piece) or _is_error_line(piece):
            return "clean", piece, start
        return "noisy", None, 0
    if any(b not in _TEXT_BYTES for b in raw[start:]):
        return "noisy", None, 0
    return "pending", None, 0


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


class _SessionPouring(Exception):
    """open() found a stream pouring into the port that it must not, or
    could not, stop (#299 r6). Carries the ConnectionError open() refuses
    with. Not a SerialException, so the open's tolerant handlers cannot
    swallow it."""

    def __init__(self, error: BaseException):
        super().__init__(str(error))
        self.error = error


class _ReceiveFailed(Exception):
    """Reading the port failed while the probe listened or read (#299 r9
    #8). The port's state is UNKNOWN, never silent. Not a SerialException,
    so the open's tolerant handlers cannot swallow it."""

    def __init__(self, cause: BaseException):
        super().__init__(f"receive failed: {cause}")
        self.cause = cause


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
        # writing anything of our own. Off by default so discovery's probes
        # stay as they are; NyquistDevice turns it on. `stop_running`: True
        # = stop it and confirm the stop; None or False = never stop, and
        # refuse the open while a stream pours in (r9).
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
        # #299 r8 (see the timing contract in the #299 probe section).
        # _proven: the port was proven silent and nothing since has made it
        # doubtful, so a query may be written. _matched: the kind a late
        # reply cleared since the last proof (taken back by an anomaly).
        self._proven = False
        self._matched: Optional[str] = None
        # An anomaly came while a reply was owed: that reply can no longer
        # be told apart, so it stays owed until the next open().
        # _settle_gave_up: a plain write already waited the full budget for
        # the reply owed now; later writes do not wait for it again.
        self._owed_lost = self._settle_gave_up = False
        # Anything that may have queued an error (bytes heard unasked, an
        # anomaly, a timeout or a refusal): popped after the read, and
        # before open() returns (r7 #3, #4).
        self._may_have_errors = False
        # Within one probe: an anomaly was seen.
        self._anomaly_seen = False
        # This open ran a verify callback. Whatever it wrote may have been
        # refused, and the refusal's error stays queued whether or not the
        # callback read the refusal's reply (r10 #5; final gate r2).
        self._verify_ran = False
        # Every non-empty error a probe of this connection popped, oldest
        # first: what the pop clears is kept here and logged, never
        # dropped unseen. Reset by each open().
        self.probe_errors_popped: List[str] = []
        # The serial in this open's first session-state reply; every later
        # one must carry it (#299 r10).
        self._board_serial: Optional[str] = None
        # The kind of the one query whose reply has not come, or None. Kept
        # on the instance, never reset per call (r6 #0).
        self._outstanding: Optional[str] = None
        # The unterminated end of the bytes read outside a query window.
        self._rxbuf = b""
        # stop_running_session(): the port never went quiet after STOP.
        self.last_stop_left_port_pouring = False
        # send_command(): the last reply's bytes as read (r6 #5).
        self.last_reply_raw: Optional[bytes] = None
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

    def detach(self) -> serial.Serial:
        """Give the open port away, and WRITE NOTHING. The caller closes it."""
        if not self.is_open():
            raise RuntimeError("Serial port not open")
        port, self._serial = self._serial, None
        return port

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
        self._verify_ran = False
        self.probe_errors_popped: List[str] = []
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
                    # r10 #5 / final gate r2: the callable's own query may
                    # have been refused, and its error stays queued even when
                    # the callable read the refusal in full, so the probe
                    # pops the queue (_settle_running_session) after ANY
                    # verify -- not only when bytes were left unread.
                    self._verify_ran = True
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
                    try:
                        send_echo = self._settle_running_session()
                    except _SessionPouring as pouring:
                        return self._refuse_open(pouring.error)
                if send_echo:
                    self._send_disable_echo()
                    if self.probe_session and self.session_active_at_open:
                        # r5 #4: firmware between fw#1353 and fw#1635
                        # refuses the setter mid-session and queues -221;
                        # pop it so the next setter's SYSTem:ERRor? reads
                        # only its own result.
                        self._drain_probe_errors()
                else:
                    self.echo_disable_skipped = True
            except _ReceiveFailed as failed:
                return self._refuse_open(self._receive_error(failed))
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
    #
    # TIMING CONTRACT (r8). A query is written only to a port PROVEN silent
    # for longer than one stream frame period, so no reply is ever read out
    # of bytes a stream may share.
    #
    # V (firmware main, r6): the CDC open handler (UsbCdc.c,
    # SET_CONTROL_LINE_STATE) writes nothing; the only USB writers are the
    # stream (streaming.c), SCPI replies and echo, a requested SD GET and the
    # WiFi bridge; SCPI is answered in order; and the slowest stream is 1 Hz
    # (SCPIInterface.c refuses a lower rate).
    # I (from that V; no hardware run has tested it): a stream to this port
    # writes at least once a second, so a port silent for longer carries
    # none. After a query to such a port, the only bytes that can come are
    # its echo, the prompt and its reply, or the late reply to an earlier
    # query of ours.
    #
    # 1. Listen without writing (_listen). No byte for SESSION_QUIET_S +
    #    VERIFY_GUARD_S (1.2 s, over the 1 s frame period): proven silent.
    #    The guard also catches replies to the caller's verify callback that
    #    were still in flight.
    # 2. A byte heard: listen on. SESSION_PROVE_S of silence is a leftover,
    #    and proves the port silent. Bytes again after a SESSION_QUIET_S gap,
    #    or one run of bytes lasting SESSION_POUR_S, are a stream to this
    #    port (POURING). Bounded: at most 1.2 + 1.5 + 2.5 s.
    # 3. POURING: the open is refused (StreamRunningError) with nothing
    #    written, unless stop_running is True (r9: connect never stops a
    #    stream on its own). With True: STOP, then SESSION_PROVE_S of
    #    silence within SESSION_STOP_QUIET_TIMEOUT_S + SESSION_PROVE_S, or
    #    the STOP was not honoured; then a condition read showing no session.
    # 4. On a proven port, any byte that is not the echo, the prompt or the
    #    reply is an anomaly: the read is UNKNOWN and never parsed. A query whose reply does not come stays owed
    #    (one at a time); its late reply, matched as a whole line, is the
    #    only unasked byte the port may carry. After a timeout or an anomaly
    #    the port is proven silent again before the next query.
    #
    # The port is opened with ``exclusive=True``: on Windows the OS refuses
    # a second opener. On POSIX that lock is advisory (re-gate #4).
    #: The silent listen, and the gap that ends a run of bytes.
    SESSION_QUIET_S = 0.3
    #: More silence before the first query: replies to the caller's verify
    #: callback still in flight land here and mark the port (r7 #5), and the
    #: two together outlast the 1 s frame period.
    VERIFY_GUARD_S = 0.9
    #: Silence that proves a port carries no stream, once anything was
    #: heard: the 1 s frame period plus margin.
    SESSION_PROVE_S = 2.5
    #: One run of bytes with no SESSION_QUIET_S gap this long: a stream.
    SESSION_POUR_S = 1.5
    #: How long the port may take to go quiet after STOP (the firmware's 5 s
    #: SD close bound, plus margin); SESSION_PROVE_S of silence comes on top.
    SESSION_STOP_QUIET_TIMEOUT_S = 6.0
    #: How long the condition read after a STOP may wait for its reply. STOP
    #: holds the SCPI task up to 500 x 10 ms while the SD manager closes the
    #: file (firmware SCPI_PerformStreamingStop), and only then is the query
    #: answered; 1 s of margin on top (r3 #3).
    SESSION_STOP_CONFIRM_S = 6.0
    #: After a reply line, how long its window stays open: a byte other
    #: than a prompt in that time makes the read an anomaly (a stale line
    #: read first is caught by the real reply right behind it).
    SESSION_REPLY_TAIL_S = 0.1
    #: How many times one query may be asked, and the time all of them may
    #: take together, a new proof of silence after a timeout included.
    SESSION_READ_TRIES = 6
    SESSION_READ_BUDGET_S = 6.0
    #: SYSTem:ERRor? pops: the error queue holds 17 entries
    #: (SCPI_ERROR_QUEUE_SIZE), plus the empty reply.
    SESSION_ERROR_POPS = 18
    #: STATus:OPERation:CONDition? bits (firmware wiki, OPER condition table).
    OPER_COND_MEASURING = 1 << 4
    OPER_COND_SD_LOGGING = 1 << 10
    _SESSION_QUERY = SESSION_STATE_QUERY
    _STOP_COMMAND = "SYSTem:STReam:STOP"
    #: SYSTem:STReam:INTerface? (0=USB, 1=WiFi, 2=SD, 3=USB+SD). Answered
    #: during a session, and its setter is refused while one runs, so it
    #: names the running session's interface. 0 and 3 stream to USB.
    _INTERFACE_QUERY = "SYSTem:STReam:INTerface?"
    _USB_INTERFACES = (0, 3)
    _ERROR_QUERY = "SYSTem:ERRor?"
    _IDN_QUERY = "*IDN?"
    #: What the board echoes back while its echo is on.
    _ECHOES = frozenset(c.upper() for c in (
        _SESSION_QUERY, _STOP_COMMAND, _INTERFACE_QUERY, _ERROR_QUERY,
        _IDN_QUERY, "SYSTem:ECHO -1"))

    def _drain_now(self) -> bytes:
        """Read and discard whatever is waiting; the bytes. A receive error
        is never silence (r9 #8): it raises _ReceiveFailed."""
        try:
            pending = self._serial.in_waiting
            if pending:
                return self._serial.read(pending)
        except (serial.SerialException, OSError) as exc:
            raise _ReceiveFailed(exc) from exc
        return b""

    def _anomaly(self) -> None:
        """A byte a proven-silent port cannot carry. The port is no longer
        proven, and a reply matched since the last proof is taken back (its
        query is owed again). A reply owed now can no longer be told apart:
        it stays owed until the next open(), and the probe reads UNKNOWN
        meanwhile. An error may have been queued."""
        self._proven = False
        self._anomaly_seen = True
        self._may_have_errors = True
        self._rxbuf = b""
        if self._matched is not None:
            self._outstanding, self._matched = self._matched, None
        if self._outstanding is not None:
            self._owed_lost = True

    def _judge(self, data: bytes) -> None:
        """Account for bytes read outside a query window. Whole lines only:
        an echo, a prompt or a blank line is filler; a line that answers the
        owed query is its late reply (taken back if an anomaly follows
        before the next proof); anything else is an anomaly. A late reply
        needs no mark of its own (r7 #3, #4): a reply is owed only after its
        read timed out or turned noisy, both of which marked the queue for
        popping, and the mark stays until the queue reads empty. An
        unterminated rest waits for its line break, unless it holds a byte
        no reply holds."""
        lines = re.split(rb"\r\n|\r|\n", self._rxbuf + data)
        self._rxbuf = lines[-1][-_UNASKED_KEEP:]
        for raw in lines[:-1]:
            if any(b not in _TEXT_BYTES for b in raw):
                self._anomaly()
                continue
            piece = _strip_prompt(raw.decode("ascii"))
            if not piece or piece.upper() in self._ECHOES:
                continue
            kind = self._outstanding
            if kind is None or not _answers(piece, kind):
                self._anomaly()
                continue
            self._outstanding, self._matched = None, kind
            if kind == REPLY_ERRQ:
                # A probe pop whose reply came late: the board has already
                # removed the entry, so it is recorded here or never.
                late = find_system_error_reply([piece])
                if late is not None:
                    self.record_popped_errors([late])
        if any(b not in _TEXT_BYTES for b in self._rxbuf):
            self._anomaly()

    def _read_more(self) -> bool:
        """One poll: judge what arrived (see _judge). Whether anything did."""
        got = self._drain_now()
        if got:
            self._judge(got)
            return True
        time.sleep(0.01)
        return False

    def _silence(self, quiet_s: float, timeout_s: float) -> bool:
        """Read until nothing has arrived for ``quiet_s``; False when
        ``timeout_s`` passes first. What arrives is judged (_judge). The
        port is polled once more right before silence is reported, so a
        byte that came during the last sleep restarts the wait (r6 #3)."""
        start = last = time.monotonic()
        while True:
            now = time.monotonic()
            if self._read_more():
                last = time.monotonic()
            elif now - last >= quiet_s:
                return True
            if now - start >= timeout_s:
                return False

    def _proof(self) -> None:
        """The port was silent for SESSION_PROVE_S: no stream reaches it
        (see the timing contract), and what was matched stands."""
        self._proven = True
        self._matched = None
        if self._outstanding is None:
            self._rxbuf = b""          # the start of a reply still owed stays

    def _ready(self, budget_s: float, lost_ok: bool = False) -> bool:
        """Whether a query may be written now. Only on a proven port with no
        reply owed; otherwise the owed reply is waited for, then
        SESSION_PROVE_S of silence proves the port again, within
        ``budget_s``. False: no query is written, the read is UNKNOWN. A
        reply owed after an anomaly is never waited for; ``lost_ok`` (the
        error-queue pops, whose replies decide no state) writes past it."""
        def owed():
            return self._outstanding is not None and not self._owed_lost

        if self._owed_lost and not lost_ok:
            return False
        if self._proven and not owed():
            return True
        end = time.monotonic() + budget_s
        while owed():
            if time.monotonic() >= end:
                return False
            self._read_more()
        if not self._silence(self.SESSION_PROVE_S, end - time.monotonic()):
            return False
        if owed() or (self._owed_lost and not lost_ok):
            return False                       # an anomaly took it back
        self._proof()
        return True

    def _listen(self):
        """Listen without writing -> (verdict, bytes heard): ``"silent"``,
        ``"leftover"`` or ``"pouring"`` (see the timing contract). What is
        heard is never parsed."""
        start = time.monotonic()
        run_start = last = None
        count = 0
        while True:
            # The clock is read BEFORE the poll, so a verdict of silence
            # always follows a poll made after its deadline (r9 #6).
            now = time.monotonic()
            data = self._drain_now()
            if not data:
                if last is None:
                    if now - start >= (self.SESSION_QUIET_S
                                       + self.VERIFY_GUARD_S):
                        return "silent", 0
                elif now - last >= self.SESSION_PROVE_S:
                    return "leftover", count
                time.sleep(0.01)
                continue
            count += len(data)
            now = time.monotonic()
            if last is not None and now - last >= self.SESSION_QUIET_S:
                return "pouring", count      # it came back: a stream
            if run_start is None:
                run_start = now
            last = now
            if now - run_start >= self.SESSION_POUR_S:
                return "pouring", count      # it never stopped: a stream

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

    def _query_window(self, query: str, kind: str, cap_s: float):
        """Write ``query`` on a proven port and read its reply window ->
        (status, line): ``"clean"`` with the reply line (see
        classify_reply_window), ``"anomaly"`` (a byte that is not the echo,
        a prompt or the reply, before the reply line or within
        SESSION_REPLY_TAIL_S after it: never parsed) or ``"timeout"`` (no
        reply line within ``cap_s``). After an anomaly or a timeout the
        query is owed; a reply cut by the cap is kept, so its line can still
        complete (r7 #2)."""
        self._write_line(query)
        buf = bytearray(self._rxbuf)
        self._rxbuf = b""
        start = time.monotonic()
        while time.monotonic() - start < cap_s:
            got = self._drain_now()
            if not got:
                time.sleep(0.01)
                continue
            buf += got
            status, line, end = _classify_window(bytes(buf), query, kind)
            if status == "clean":
                if kind == REPLY_ERRQ:
                    # Final gate r4 #1: a pop is recorded where its reply is
                    # recognised, before the tail is judged. The board has
                    # already removed the entry, so a tail anomaly that
                    # discards this line must not discard the record too.
                    popped = find_system_error_reply([line])
                    if popped is not None:
                        self.record_popped_errors([popped])
                # What follows the reply line, for SESSION_REPLY_TAIL_S, is
                # judged too: anything but a prompt makes it an anomaly.
                tail = bytes(buf[end:])
                until = time.monotonic() + self.SESSION_REPLY_TAIL_S
                while True:
                    # Polled once more after the window closes, so a byte
                    # that came in its last sleep is judged (r9 #7).
                    now = time.monotonic()
                    tail += self._drain_now()
                    if now >= until:
                        break
                    time.sleep(0.01)
                if kind == REPLY_STATE and not _BARE_PROMPT.fullmatch(tail):
                    # Only a bare prompt may follow the state line: every
                    # read is on a port proven silent (r10).
                    self._anomaly()
                self._judge(tail)
                # An unterminated rest that is not the start of a prompt is
                # a foreign byte too (r8 #4).
                rest = self._rxbuf.decode("ascii", "replace").strip().upper()
                if rest and not _PROMPT.startswith(rest):
                    self._anomaly()
                if not self._proven:
                    return "anomaly", None
                return status, line
            if status == "noisy":
                self._outstanding = kind
                self._anomaly()
                return "anomaly", None
        self._outstanding = kind
        self._settle_gave_up = False
        self._proven = False
        self._may_have_errors = True
        self._rxbuf = bytes(buf)[-_UNASKED_KEEP:]
        return "timeout", None

    def _read_state(self, query: str, hi: int, kind: str = REPLY_INT,
                    budget_s: Optional[float] = None, cap_s: float = 1.0):
        """Ask ``query`` -> (value, refused). Value is the integer (or, for
        REPLY_IDN, the identity line), None when it cannot be read: UNKNOWN,
        never "no session". A SCPI error line is ``refused``.

        Each attempt waits until a query may be written (_ready) and reads
        one reply window (_query_window). A timeout is asked again, once
        its reply has come and the port is proven again; an anomaly or an
        out-of-range value ends it with UNKNOWN. Bounded by
        SESSION_READ_TRIES and ``budget_s``."""
        budget = self.SESSION_READ_BUDGET_S if budget_s is None else budget_s
        deadline = time.monotonic() + budget
        for _ in range(self.SESSION_READ_TRIES):
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not self._ready(remaining):
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            status, line = self._query_window(query, kind,
                                              min(cap_s, remaining))
            if status == "timeout":
                continue
            if status != "clean":
                break
            if _is_error_line(line):
                self._may_have_errors = True
                return None, True
            if kind == REPLY_IDN:
                return line, False
            if kind == REPLY_STATE:
                # Only THIS board's identity makes it the reply (r10).
                m = SESSION_STATE_REPLY.fullmatch(line)
                serial = m["serial"].upper()
                if self._board_serial is None:
                    self._board_serial = serial
                value = (int(m["cond"]) if serial == self._board_serial
                         else -1)
            else:
                value = int(line)
            if 0 <= value <= hi:
                return value, False
            self._anomaly()
            break
        return None, False

    def _drain_probe_errors(self) -> None:
        """Pop SYSTem:ERRor? until the queue reads empty, so the next
        caller's SYSTem:ERRor? sees only its own errors (r3 #4). Bounded by
        SESSION_ERROR_POPS; a reply that does not parse ends it. Only an
        empty queue clears the marks that called for it.

        Each popped entry is recorded by _query_window or _judge, where its
        reply is recognised. A pop whose reply misses its window stays owed:
        open()'s echo setter records it if it lands in that setter's drain
        (_record_late_probe_pop; it used to be discarded there, which left it
        owed and stalled every later command, final gate r4 #0), and
        otherwise the next write waits for it and _judge records it."""
        for _ in range(self.SESSION_ERROR_POPS):
            if not self._ready(self.SESSION_READ_BUDGET_S, lost_ok=True):
                return
            status, line = self._query_window(self._ERROR_QUERY, REPLY_ERRQ,
                                              1.0)
            reply = (find_system_error_reply([line]) if status == "clean"
                     else None)
            if reply is None:
                return
            if reply.startswith("0,"):
                self._may_have_errors = False
                return

    def _state(self, query: str, hi: int, **kw):
        """_read_state, then pop what may have been queued: a refusal, a
        late reply carrying an error (r7 #3), a timeout, bytes heard. A
        reply still owed is waited for first (_ready), so it, and an error
        in it, is read before the pop and never swallowed later by open()'s
        echo setter (r6 #6)."""
        value, _ = self._read_state(query, hi, **kw)
        if self._may_have_errors:
            self._drain_probe_errors()
        return value

    def _session_state(self, after_stop: bool = False):
        """(cond, streaming_here) from the stream-safe queries.

        The condition comes from SESSION_STATE_QUERY, whose reply must be
        one line of SESSION_STATE_REPLY carrying the serial this open's
        first such reply proved; anything else is UNKNOWN (#299 r10).
        ``streaming_here`` is True when the condition has bit 4
        (measuring) and SYSTem:STReam:INTerface? is USB or USB+SD, False
        when either says otherwise, None when either cannot be read."""
        if after_stop:
            cond = self._state(self._SESSION_QUERY, 0xFFFF, kind=REPLY_STATE,
                               budget_s=self.SESSION_STOP_CONFIRM_S,
                               cap_s=self.SESSION_STOP_CONFIRM_S)
        else:
            cond = self._state(self._SESSION_QUERY, 0xFFFF, kind=REPLY_STATE)
        if cond is None:
            return None, None
        if not cond & self.OPER_COND_MEASURING:
            return cond, False
        iface = self._state(self._INTERFACE_QUERY, 3)
        if iface is None:
            return cond, None
        return cond, iface in self._USB_INTERFACES

    def _stop_and_prove(self) -> bool:
        """Send the stream-safe STOP, then require SESSION_PROVE_S of
        silence within SESSION_STOP_QUIET_TIMEOUT_S + SESSION_PROVE_S. False
        when it never comes: the STOP was not honoured."""
        self._write_line(self._STOP_COMMAND)
        if not self._silence(self.SESSION_PROVE_S,
                             self.SESSION_STOP_QUIET_TIMEOUT_S
                             + self.SESSION_PROVE_S):
            self._proven = False
            return False
        self._proof()
        return True

    def query_identity(self) -> Optional[str]:
        """``*IDN?`` read as a reply window (see _read_state): the whole
        identity line, or None. For a port a stream may still reach, where
        a plain query could take a sample for the identity.

        Through _state, so what the read may have queued (a refusal, one
        matched late after its attempt timed out) is popped before the
        caller's next setter reads SYSTem:ERRor? (r10 #4, merge audit
        #5)."""
        if not self.is_open():
            raise RuntimeError("Serial port not open")
        return self._state(self._IDN_QUERY, 0, kind=REPLY_IDN)

    def _receive_error(self, failed: "_ReceiveFailed"):
        """The ConnectionError for a receive failure during the probe: the
        state is unknown, so the open is refused (r9 #8)."""
        from ..exceptions import ConnectionError as DAQiFiConnectionError
        err = DAQiFiConnectionError(
            f"reading {self.port} failed while its state was being read "
            f"({failed.cause}); the state is unknown, so the port was "
            "released")
        err.session_stream_pouring = None
        err.session_condition = None
        err.__cause__ = failed.cause
        return err

    def _stop_error(self, cond: Optional[int]):
        """The ConnectionError for a stop_running=True stop that was not
        confirmed: the port never went quiet after STOP (``cond`` None and
        last_stop_left_port_pouring), the condition could not be read
        after it, or it still shows a session."""
        from ..exceptions import ConnectionError as DAQiFiConnectionError
        if self.last_stop_left_port_pouring:
            msg = (f"a stream pours into {self.port} and did not stop after "
                   f"{self._STOP_COMMAND}: the port never went quiet")
        elif cond is None:
            msg = (f"{self._STOP_COMMAND} was sent to {self.port} but "
                   f"{self._SESSION_QUERY} gave no readable reply, so the "
                   "stop is not confirmed")
        else:
            msg = (f"the board on {self.port} still reports a session after "
                   f"{self._STOP_COMMAND} (condition {cond})")
        err = DAQiFiConnectionError(msg)
        err.session_stream_pouring = bool(self.last_stop_left_port_pouring)
        err.session_condition = cond
        return err

    def _settle_running_session(self) -> bool:
        """Find a session left running, stop it only when ``stop_running``
        is True, and record what was found. Returns whether open() should
        send the echo setter: always, except while a stream may still
        reach this port. Raises _SessionPouring when open() must refuse.
        See the timing contract above.

        1. Listen (_listen). POURING: unless ``stop_running`` is True,
           refuse the open with StreamRunningError, nothing written. With
           True: STOP, prove silence, confirm.
        2. Otherwise (silent, or a leftover) the port is proven: read the
           state with the stream-safe queries. Only ``stop_running=True``
           stops, and its stop must be confirmed.

        A stop_running=True stop counts only when the port goes quiet after
        STOP and the condition read after that shows no session; anything
        else refuses the open (_stop_error). Nothing is ever stopped
        otherwise (#299 r9).
        """
        self._proven = self._owed_lost = self._settle_gave_up = False
        self._matched = self._outstanding = None
        self._rxbuf = b""
        self._may_have_errors = False
        self._anomaly_seen = False
        self._board_serial = None
        verdict, count = self._listen()
        self.session_bytes_at_open = count
        self._may_have_errors = count > 0 or self._verify_ran
        session_bits = self.OPER_COND_MEASURING | self.OPER_COND_SD_LOGGING
        stop = self.stop_running is True
        if verdict == "pouring":
            if not stop:
                from ..exceptions import StreamRunningError
                raise _SessionPouring(StreamRunningError(self.port))
            found = True
        else:
            self._proof()
            # Asked even when stop_running is True, so that
            # session_stopped_at_open can say whether a session was there
            # to stop (re-gate #7).
            cond, streaming_here = self._session_state()
            found = cond is not None and bool(cond & session_bits)
        if stop:
            self.last_stop_left_port_pouring = not self._stop_and_prove()
            cond = streaming_here = None
            if not self.last_stop_left_port_pouring:
                # What was read before the stop no longer describes the
                # board (r3 #5).
                cond, streaming_here = self._session_state(after_stop=True)
            if cond is None or cond & session_bits:
                raise _SessionPouring(self._stop_error(cond))
        active = None if cond is None else bool(cond & session_bits)
        # Only a session that was there, and is confirmed gone (re-gate #7).
        self.session_stopped_at_open = bool(stop and found)
        self.session_condition_at_open = cond
        self.session_active_at_open = active
        self.session_streaming_here_at_open = streaming_here
        # A stream may still reach this port: one to it, or the interface
        # unknown while measuring (r5 #3) or after an anomaly. (After a
        # confirmed stop the condition has no measuring bit, so
        # streaming_here is False.)
        measuring = cond is not None and bool(cond & self.OPER_COND_MEASURING)
        pouring = streaming_here is True or (
            streaming_here is None and (measuring or self._anomaly_seen))
        self.session_stream_pouring_at_open = pouring
        # A reply still owed here outlasted the read's own error pop, which
        # waited for it (see _state); it is left for the caller to pop.
        if self._may_have_errors and (self._outstanding is None
                                      or self._owed_lost):
            self._drain_probe_errors()
        return not pouring

    def record_popped_errors(self, replies) -> None:
        """Keep and log every non-empty ``SYSTem:ERRor?`` reply that this
        connection's own queue-clearing popped: the queue may hold an older
        error that no probe caused (an earlier session's, or another
        transport's), and it must never be dropped unseen. ``0,...`` replies
        and drain_errors()'s DRAIN_INCONCLUSIVE sentinel are not errors the
        board held, so they are skipped."""
        for reply in replies:
            text = str(reply).strip()
            if not text or text.startswith("0,") or text.startswith("99999,"):
                continue
            # Final gate r4 #3: send_query strips quotes from both ends, so
            # drain_errors() hands over '-200,"Undefined header' while the
            # probe sees the whole reply. One shape for both paths.
            if re.fullmatch(r'-?\d+,"[^"]*', text):
                text += '"'
            self.probe_errors_popped.append(text)
            _log.warning("connection probe popped a queued board error: %s",
                         text)

    @property
    def probe_may_have_left_errors(self) -> bool:
        """Whether the last probe may have left an error queued that it
        could not pop: a reply is still owed, or the queue was not read
        empty after something that may have queued one. The caller then
        pops the queue (r6 #6)."""
        return bool(self._may_have_errors or self._outstanding is not None)

    def stop_running_session(self) -> Optional[int]:
        """Stop whatever session the board is running, whoever started it.
        Sends STOP and requires SESSION_PROVE_S of silence (within
        SESSION_STOP_QUIET_TIMEOUT_S + SESSION_PROVE_S); then reads
        the state (SESSION_STATE_QUERY) on the proven port, waiting out the
        firmware's SD close (r3 #3). Disables the echo once the board
        confirms it is idle, and returns that condition. None when the port
        never went quiet (``last_stop_left_port_pouring`` is then True) or
        the condition cannot be read. A failure of the echo setter is
        recorded in ``last_echo_error`` and does not hide the confirmed stop
        (r3 #7). Raises RuntimeError when the port is not open."""
        if not self.is_open():
            raise RuntimeError("Serial port not open")
        if self._outstanding is None:
            self._rxbuf = b""      # the rest of a reply still owed is kept
        self.last_stop_left_port_pouring = not self._stop_and_prove()
        if self.last_stop_left_port_pouring:
            return None
        cond, _ = self._session_state(after_stop=True)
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
        heard = bytearray()
        while time.monotonic() < deadline and empty_polls < 2:
            try:
                pending = self._serial.in_waiting
            except (serial.SerialException, OSError):
                break
            if pending:
                try:
                    heard += self._serial.read(pending)
                except (serial.SerialException, OSError):
                    break
                empty_polls = 0
            else:
                empty_polls += 1
            time.sleep(0.02)
        self._record_late_probe_pop(bytes(heard))
        # Belt-and-suspenders: explicit input-buffer reset so any
        # bytes still in flight when we stopped polling don't bleed
        # into the next caller's read (e.g. discovery's *IDN?).
        try:
            if hasattr(self._serial, "reset_input_buffer"):
                self._serial.reset_input_buffer()
        except (serial.SerialException, OSError):
            pass

    def _record_late_probe_pop(self, heard: bytes) -> None:
        """A probe SYSTem:ERRor? reply still owed when the echo setter runs
        has already removed its entry from the board: if it is among the
        bytes the setter discards, record it (#311 final gate r4 #0). One
        reply is owed at most, so the first error-shaped line is it.

        Whole lines only, as _judge reads them (final gate r6 #0): the
        start of the reply _query_window kept in _rxbuf is joined to what
        the setter read, and an unterminated rest is kept there for the
        next reader to finish, never recorded as a cut-off reply."""
        if self._outstanding != REPLY_ERRQ or not heard:
            return
        lines = re.split(rb"\r\n|\r|\n", self._rxbuf + heard)
        self._rxbuf = lines[-1][-_UNASKED_KEEP:]
        for raw in lines[:-1]:
            piece = _strip_prompt(raw.decode("ascii", "replace"))
            popped = find_system_error_reply([piece]) if piece else None
            if popped is not None:
                self.record_popped_errors([popped])
                self._outstanding = None
                self._rxbuf = b""
                return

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

    def send_command(self, command: str, delay: float = 0.1,
                     expect_reply: bool = True,
                     until: Optional["re.Pattern[bytes]"] = None) -> str:
        """
        Send SCPI command and read response.

        Args:
            command: SCPI command string (without terminator)
            delay: Delay in seconds before reading response
            expect_reply: False for a setting, which the device does not
                answer. Then nothing is read and the response is empty.
                A ``**ERROR`` line of a refusal is left for the next read,
                so follow it with a query that passes ``until``.
            until: The reply that ends the read. Its first group is the
                response, and what came before it is dropped. It may take
                twice the timeout, because the device can still be busy
                with a setting that was not waited for. Without a match in
                that time the response is empty, because a part of a reply
                is not an answer. ``last_reply_raw`` has what did arrive.

        Returns:
            Response string (stripped of whitespace)

        Raises:
            RuntimeError: If serial port not open or communication fails
        """
        if not self.is_open():
            raise RuntimeError("Serial port not open")

        try:
            # #299 r8 #5: one query outstanding on the connection, plain or
            # probe. A probe reply still owed is read first, so this read
            # cannot swallow it.
            self._settle_owed_before_plain_write()
            if not expect_reply and self._serial.in_waiting:
                # Bytes of an earlier exchange. The read below would have
                # taken them; the next query must not.
                self._serial.read(self._serial.in_waiting)
            # Send command with CR terminator
            cmd_bytes = (command + "\r").encode('ascii')
            self._serial.write(cmd_bytes)
            # #299 r8: its reply may still be in flight when this returns,
            # so the probe proves the port silent again before its next
            # query.
            self._proven = False
            # #263: bounded, no flush(). A stall raises SerialTimeoutException,
            # which the handler below reports as a RuntimeError.
            self._drain_bounded(self.send_drain_timeout)

            # Wait for device to process
            time.sleep(delay)

            if not expect_reply:
                self.last_reply_raw = b""
                return ""

            # Read all available data
            response = b""
            start_time = time.time()
            timeout = self.timeout if until is None else 2 * self.timeout

            while (time.time() - start_time) < timeout:
                if self._serial.in_waiting > 0:
                    chunk = self._serial.read(self._serial.in_waiting)
                    response += chunk
                    if until is not None:
                        match = until.search(response)
                        if match:
                            self.last_reply_raw = response
                            return match.group(1).decode('ascii', errors='ignore').strip()
                        continue
                    # Give a bit more time for any trailing data
                    time.sleep(0.05)
                    # If nothing more comes, we're done
                    if self._serial.in_waiting == 0:
                        break
                else:
                    # No data yet, wait a bit
                    time.sleep(0.01)

            # The bytes as read, terminators included (#299 r6 #5: an
            # identity needs its own terminator).
            self.last_reply_raw = response
            if until is not None:
                return ""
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

        except (serial.SerialException, OSError, _ReceiveFailed) as e:
            raise RuntimeError(f"Serial communication error: {e}")

    #: How long a plain write keeps reading while the start of an owed reply
    #: waits for its line end, so the reply is matched whole instead of being
    #: split between this wait and the command's own read (#311 r11 #0).
    SETTLE_PARTIAL_S = 0.25

    def _settle_owed_before_plain_write(self) -> None:
        """Wait, bounded by SESSION_READ_BUDGET_S, for a probe reply still
        owed (#299 r8 #5), so this read cannot swallow it. One that never
        comes stays owed, and the probe's next read is UNKNOWN.

        Once one wait has given up, later writes do not wait for the same
        reply again, but each still polls once for what has already
        arrived, and reads on for up to SETTLE_PARTIAL_S while the start of
        a reply waits for its line end (#311 r11 #0). Without that poll a
        reply that came in the meantime was read into the command's own
        reply, or into a downloaded file."""
        def owed():
            return self._outstanding is not None and not self._owed_lost

        budget = 0.0 if self._settle_gave_up else self.SESSION_READ_BUDGET_S
        end = time.monotonic() + budget
        while owed():
            self._read_more()                  # at least one poll
            if time.monotonic() >= end:
                break
        end = time.monotonic() + self.SETTLE_PARTIAL_S
        while owed() and self._reply_started() and time.monotonic() < end:
            self._read_more()
        self._settle_gave_up = owed()

    def _reply_started(self) -> bool:
        """Whether the kept unterminated rest is the start of a reply (not
        empty, and not a prompt or the start of one)."""
        rest = _strip_prompt(self._rxbuf.decode("ascii", "ignore"))
        return bool(rest) and not _PROMPT.startswith(rest.upper())

    def settle_owed_for_download(self) -> None:
        """_settle_owed_before_plain_write() for a write outside
        send_command(), such as an SD download's GET. A port that fails
        during it raises RuntimeError, as send_command() does, never the
        private _ReceiveFailed (#311 r11 #1)."""
        try:
            self._settle_owed_before_plain_write()
        except _ReceiveFailed as e:
            raise RuntimeError(f"Serial communication error: {e}") from e

    def send_query(self, query: str, delay: float = 0.1,
                   until: Optional["re.Pattern[bytes]"] = None) -> str:
        """
        Send SCPI query (command ending with '?') and return response.

        Args:
            query: SCPI query string (should end with '?')
            delay: Delay in seconds before reading response

        Returns:
            Response value (stripped of whitespace and quotes)
        """
        response = self.send_command(query, delay, until=until)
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

        return self.send_command_with_error(cmd, delay, expect_reply=False)

    def send_command_with_error(
        self, command: str, delay: float = 0.1, expect_reply: bool = True,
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

        ``expect_reply=False`` is for a setting that takes effect at once:
        it does not wait out the timeout for a reply that never comes
        (#343). Leave it True for a command that needs that time before the
        next one, such as a power change or a card operation.
        """
        if expect_reply:
            self.send_command(command, delay)
            error = self.send_query("SYSTem:ERRor?", 0.1)
        else:
            self.send_command(command, delay, expect_reply=False)
            error = self.send_query("SYSTem:ERRor?", 0, until=_ERROR_REPLY)
            if not error and self.last_reply_raw:
                # Not in the error text: check_setter_response() would find
                # "No error" in a reply that lost only its line end.
                _log.warning("%s: the reply to SYSTem:ERRor? is not whole: %r",
                             command, self.last_reply_raw)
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
        self, max_iterations: int = 256, empty_budget: int = 3,
        record: bool = False,
    ) -> list[str]:
        """Pop ``SYST:ERR?`` until the queue reports ``"No error"``,
        ``empty_budget`` consecutive empty/unparseable replies arrive,
        or ``max_iterations`` is hit. Returns the popped errors.

        ``record=True`` (connect()'s own queue-clear) records each popped
        error with :meth:`record_popped_errors` the moment it is popped, so
        a failure part-way still leaves what was already removed from the
        board on record (#311 final gate r4 #2).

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
            if record:
                self.record_popped_errors([stripped])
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
