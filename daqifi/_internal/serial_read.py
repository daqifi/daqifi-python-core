"""One large read for the bulk serial paths on Windows (#326).

The test suite's reader lost whole 512-byte USB packets on Windows when it
read a busy port as ``n = port.in_waiting; port.read(n)``, and none with one
large blocking read (daqifi-nyquist-firmware#1470; python-core itself was not
seen to lose data). :func:`read_backlog` is that read. The port's timeout is
set once at open (:func:`port_read_timeout`), never per read: on Windows
pyserial's setter re-runs the port configuration, which failed on the bench
(daqifi-python-test-suite#918).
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
    read ``timeout`` is above 0 and at most WIN_PORT_READ_TIMEOUT_S, on
    Windows: with ``None`` a read would wait for all WIN_READ_SIZE bytes,
    and a longer timeout would hold a caller's deadline that long. Any
    other port gets the in_waiting read. ``windows`` overrides the platform
    check, for tests."""
    windows = sys.platform == "win32" if windows is None else windows
    if not windows or type(port).__module__.split(".")[0] != "serial":
        return False
    timeout = getattr(port, "timeout", None)
    return (isinstance(timeout, (int, float)) and not isinstance(timeout, bool)
            and 0 < timeout <= WIN_PORT_READ_TIMEOUT_S)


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
