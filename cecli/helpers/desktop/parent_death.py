"""Parent-death cleanup for bridge-owned child processes.

The bridge and the processes it spawns use ``start_new_session`` on Linux so a
terminal or shell cannot signal them. That also means they escape the normal
process-group cleanup when their parent dies, so Linux opts into the kernel's
parent-death signal and Windows watches the desktop parent PID directly.
"""

from __future__ import annotations

import ctypes
import os
import signal
import sys
from typing import Callable

_PR_SET_PDEATHSIG = 1
KEEP_ON_PARENT_EXIT = "CECLI_DESKTOP_KEEP_ON_PARENT_EXIT"
PARENT_PID_ENV = "CECLI_DESKTOP_PARENT_PID"
_SYNCHRONIZE = 0x00100000
_INFINITE = 0xFFFFFFFF
_WINDOWS_INVALID_PARAMETER = 87
_armed = False


def arm_parent_death() -> None:
    """Ask the OS to terminate this process when its parent exits."""
    global _armed

    if _armed:
        return

    if os.environ.get(KEEP_ON_PARENT_EXIT, "").lower() in (
        "1",
        "true",
        "yes",
        "on",
    ):
        return

    if os.name == "nt":
        _arm_windows_parent_death()
        _armed = True
        return

    if not sys.platform.startswith("linux"):
        return

    parent_pid = os.getppid()
    if parent_pid <= 1:
        return

    try:
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(_PR_SET_PDEATHSIG, int(signal.SIGTERM), 0, 0, 0) != 0:
            return
    except OSError:
        return

    if os.getppid() != parent_pid:
        raise SystemExit(0)

    _armed = True


def child_parent_death_hook() -> Callable[[], None] | None:
    """Return a pre-exec hook that ties a Linux child to this process."""
    if not sys.platform.startswith("linux"):
        return None

    parent_pid = os.getpid()
    try:
        libc = ctypes.CDLL(None, use_errno=True)
    except OSError:
        return None

    def arm() -> None:
        libc.prctl(_PR_SET_PDEATHSIG, int(signal.SIGTERM), 0, 0, 0)
        if os.getppid() != parent_pid:
            os._exit(0)

    return arm


def _arm_windows_parent_death() -> None:
    """Exit when the desktop parent PID passed in the environment exits."""
    raw = os.environ.get(PARENT_PID_ENV)
    if not raw:
        return

    try:
        parent_pid = int(raw)
    except ValueError:
        return

    if parent_pid <= 0:
        return

    import threading
    from ctypes import WinDLL, c_ulong, c_void_p, get_last_error

    kernel32 = WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [c_ulong, c_ulong, c_ulong]
    kernel32.OpenProcess.restype = c_void_p
    kernel32.WaitForSingleObject.argtypes = [c_void_p, c_ulong]
    kernel32.WaitForSingleObject.restype = c_ulong

    handle = kernel32.OpenProcess(_SYNCHRONIZE, 0, parent_pid)
    if not handle:
        if get_last_error() == _WINDOWS_INVALID_PARAMETER:
            os._exit(0)
        return

    def watch() -> None:
        kernel32.WaitForSingleObject(handle, _INFINITE)
        os._exit(0)

    threading.Thread(target=watch, name="cecli-parent-watch", daemon=True).start()
