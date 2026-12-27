"""Reading a serial backlog without losing USB packets on Windows (#326).

On Windows, reading a busy USB CDC port as ``n = port.in_waiting;
port.read(n)`` has been measured to lose whole 512-byte USB packets: the
device's wire-confirmed byte counter exceeded the bytes the host received by
exactly 512*k, with no error anywhere, while one large blocking read lost
none (daqifi-nyquist-firmware#1470, measured in the test suite's reader). The
mechanism below pyserial is not established; keeping a large read pending is
what the measurement supports.

:func:`read_backlog` is that read for the paths that carry bulk data. On a
real pyserial port on Windows it makes one ``read`` of up to
:data:`WIN_READ_SIZE` bytes, which returns when that many have arrived or the
port's own read timeout has passed. Everywhere else (POSIX, TCP streams,
fakes) it reads what is waiting, as before.

It never changes the port's timeout: on Windows pyserial's ``timeout`` setter
re-runs the whole port configuration (SetCommState included), which failed
on the bench when done per read (daqifi-python-test-suite#918). Instead
python-core opens its serial ports on Windows with the read timeout
:func:`port_read_timeout` gives, :data:`WIN_PORT_READ_TIMEOUT_S`: one read
then returns within about that long however slowly data arrives (a
streaming display sees data within ~50 ms at 10 Hz as at 3 kHz), and it is
the timeout the lossless measurement used.
"""

import sys
from typing import Any, Optional

#: One read of up to this many bytes on the Windows path (the measured form).
WIN_READ_SIZE = 64 * 1024
#: The read timeout python-core gives its serial ports on Windows, at open.
WIN_PORT_READ_TIMEOUT_S = 0.05


def port_read_timeout(default: Optional[float],
                      windows: Optional[bool] = None) -> Optional[float]:
    """The read timeout to open a serial port with: WIN_PORT_READ_TIMEOUT_S
    on Windows, ``default`` elsewhere. Pass it at open (or with the other
    open-time settings), never per read."""
    windows = sys.platform == "win32" if windows is None else windows
    return WIN_PORT_READ_TIMEOUT_S if windows else default


def uses_blocking_read(port: Any, windows: Optional[bool] = None) -> bool:
    """Does :func:`read_backlog` read ``port`` with the Windows blocking read?
    Only a pyserial port (its class lives in the ``serial`` package) whose
    read ``timeout`` is a positive number, on Windows: with ``None`` a read
    would wait for all WIN_READ_SIZE bytes, and with 0 it is the
    in_waiting read again. ``windows`` overrides the platform check, for
    tests."""
    windows = sys.platform == "win32" if windows is None else windows
    if not windows or type(port).__module__.split(".")[0] != "serial":
        return False
    timeout = getattr(port, "timeout", None)
    return (isinstance(timeout, (int, float)) and not isinstance(timeout, bool)
            and timeout > 0)


def read_backlog(port: Any, cap: Optional[int] = None,
                 windows: Optional[bool] = None) -> bytes:
    """Read what ``port`` has for us now -> bytes, possibly empty.

    On the Windows path (:func:`uses_blocking_read`): one ``read`` of
    ``max(cap or 0, WIN_READ_SIZE)`` bytes, waiting at most the port's read
    timeout. Elsewhere, as the callers did before: ``read(in_waiting)``
    (at most ``cap`` bytes when given) when bytes are waiting, else ``b""``
    without a read. Errors from the port reach the caller on both paths."""
    if uses_blocking_read(port, windows):
        return port.read(max(cap or 0, WIN_READ_SIZE))
    waiting = port.in_waiting
    if not waiting:
        return b""
    return port.read(waiting if cap is None else min(waiting, cap))
