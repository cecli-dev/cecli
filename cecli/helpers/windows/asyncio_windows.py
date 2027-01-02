"""Windows event loops that survive a broken self-pipe.

Windows has no ``socket.socketpair`` over ``AF_UNIX``; asyncio emulates its
wakeup socket pair with loopback TCP instead. If the OS aborts that connection
(sleep/resume, adapter reset, firewall), the stock selector loop re-raises on
every iteration and floods stderr while spinning, and the stock proactor loop
stops reading its pipe. These subclasses install a fresh socket pair silently.
"""

from __future__ import annotations

import asyncio
import selectors
import signal
import socket
import threading
from typing import Any


def _new_self_pipe() -> tuple[socket.socket, socket.socket]:
    ssock, csock = socket.socketpair()
    ssock.setblocking(False)
    csock.setblocking(False)
    return ssock, csock


class ResilientSelectorEventLoop(asyncio.SelectorEventLoop):
    """Selector loop that replaces a reset self-pipe without error spam."""

    def __init__(self, selector: Any = None) -> None:
        self._self_pipe_lock = threading.RLock()
        super().__init__(selector)

    def _make_self_pipe(self) -> None:
        with self._self_pipe_lock:
            super()._make_self_pipe()

    def _close_self_pipe(self) -> None:
        with self._self_pipe_lock:
            if self._ssock is None:
                return
            super()._close_self_pipe()

    def _write_to_self(self) -> None:
        with self._self_pipe_lock:
            super()._write_to_self()

    def _read_from_self(self) -> None:
        while True:
            try:
                data = self._ssock.recv(4096)
            except InterruptedError:
                continue
            except BlockingIOError:
                return
            except OSError:
                self._reset_self_pipe()
                return

            if not data:
                self._reset_self_pipe()
                return

            self._process_self_data(data)

    def _reset_self_pipe(self) -> None:
        with self._self_pipe_lock:
            old_ssock, old_csock = self._ssock, self._csock

            if old_ssock is not None:
                try:
                    self._remove_reader(old_ssock.fileno())
                except (KeyError, ValueError, OSError):
                    pass

            for sock in (old_ssock, old_csock):
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass

            try:
                self._ssock, self._csock = _new_self_pipe()
            except OSError:
                if old_ssock is not None:
                    self._internal_fds -= 1
                self._ssock = self._csock = None
                self.call_later(1.0, self._retry_self_pipe)
                return

            self._add_reader(self._ssock.fileno(), self._read_from_self)

    def _retry_self_pipe(self) -> None:
        if self.is_closed() or self._ssock is not None:
            return

        with self._self_pipe_lock:
            try:
                self._ssock, self._csock = _new_self_pipe()
            except OSError:
                self.call_later(1.0, self._retry_self_pipe)
                return

            self._internal_fds += 1
            self._add_reader(self._ssock.fileno(), self._read_from_self)


if hasattr(asyncio, "ProactorEventLoop"):

    class ResilientProactorEventLoop(asyncio.ProactorEventLoop):
        """Proactor loop that rebuilds its wakeup pipe instead of stalling."""

        def __init__(self) -> None:
            self._self_pipe_lock = threading.RLock()
            super().__init__()

        def _make_self_pipe(self) -> None:
            with self._self_pipe_lock:
                super()._make_self_pipe()

        def _close_self_pipe(self) -> None:
            with self._self_pipe_lock:
                if self._ssock is None:
                    return
                super()._close_self_pipe()

        def _write_to_self(self) -> None:
            with self._self_pipe_lock:
                super()._write_to_self()

        def _loop_self_reading(self, f: Any = None) -> None:
            try:
                if f is not None:
                    if not f.result():
                        raise ConnectionResetError("self-pipe closed")

                if self._self_reading_future is not f:
                    return

                f = self._proactor.recv(self._ssock, 4096)
            except asyncio.CancelledError:
                return
            except (SystemExit, KeyboardInterrupt):
                raise
            except BaseException:
                self._reset_self_pipe()
                return

            self._self_reading_future = f
            f.add_done_callback(self._loop_self_reading)

        def _reset_self_pipe(self) -> None:
            with self._self_pipe_lock:
                self._self_reading_future = None
                old_ssock, old_csock = self._ssock, self._csock

                try:
                    self._ssock, self._csock = _new_self_pipe()
                except OSError:
                    if old_ssock is not None:
                        self._internal_fds -= 1
                    self._ssock = self._csock = None

                for sock in (old_ssock, old_csock):
                    if sock is not None:
                        try:
                            sock.close()
                        except OSError:
                            pass

                if self._ssock is None:
                    self.call_later(1.0, self._retry_self_reading)
                    return

                if threading.current_thread() is threading.main_thread():
                    try:
                        signal.set_wakeup_fd(self._csock.fileno())
                    except (ValueError, OSError):
                        pass

            self._loop_self_reading()

        def _retry_self_reading(self) -> None:
            if self.is_closed() or self._ssock is not None:
                return

            with self._self_pipe_lock:
                try:
                    self._ssock, self._csock = _new_self_pipe()
                except OSError:
                    self.call_later(1.0, self._retry_self_reading)
                    return

                self._internal_fds += 1

            self._loop_self_reading()

    _proactor_loop: Any = ResilientProactorEventLoop
else:
    _proactor_loop = None


class _ResilientSelectorEventLoopPolicy(asyncio.DefaultEventLoopPolicy):
    """``WindowsSelectorEventLoopPolicy`` returning the resilient loop."""

    def new_event_loop(self) -> asyncio.AbstractEventLoop:
        return ResilientSelectorEventLoop(selectors.SelectSelector())


def install_windows_event_loop_policy() -> None:
    """Install the Windows selector-event-loop policy used by cecli."""
    if hasattr(asyncio, "set_event_loop_policy"):
        asyncio.set_event_loop_policy(_ResilientSelectorEventLoopPolicy())


def new_proactor_event_loop() -> asyncio.AbstractEventLoop | None:
    """Return a resilient proactor loop on Windows, otherwise ``None``."""
    return _proactor_loop() if _proactor_loop is not None else None
