"""Textual TUI interface for cecli.

This package provides an experimental TUI (Terminal User Interface) for cecli
using the Textual framework. Launch with: cecli --tui
"""

import atexit
import queue
import sys
import weakref

from cecli.commands import ReloadProgramSignal

from .app import TUI
from .io import TextualInputOutput
from .worker import CoderWorker

__all__ = ["TUI", "TextualInputOutput", "CoderWorker", "create_tui_io", "launch_tui"]


def create_tui_io(args, editing_mode):
    """Create TUI IO instance and communication queues.

    Args:
        args: Parsed command line arguments
        editing_mode: EditingMode.VI or EditingMode.EMACS

    Returns:
        Tuple of (io, output_queue, input_queue)
    """
    output_queue = queue.Queue()
    input_queue = queue.Queue()

    io = TextualInputOutput(
        output_queue=output_queue,
        input_queue=input_queue,
        pretty=True,
        yes=args.yes_always,
        input_history_file=args.input_history_file,
        chat_history_file=args.chat_history_file,
        input=None,
        output=None,
        user_input_color=args.user_input_color,
        tool_output_color=args.tool_output_color,
        tool_warning_color=args.tool_warning_color,
        tool_error_color=args.tool_error_color,
        completion_menu_color=args.completion_menu_color,
        completion_menu_bg_color=args.completion_menu_bg_color,
        completion_menu_current_color=args.completion_menu_current_color,
        completion_menu_current_bg_color=args.completion_menu_current_bg_color,
        assistant_output_color=args.assistant_output_color,
        code_theme=args.code_theme,
        dry_run=args.dry_run,
        encoding=args.encoding,
        line_endings=args.line_endings,
        editingmode=editing_mode,
        fancy_input=False,
        multiline_mode=args.multiline,
        notifications=args.notifications,
        notifications_command=args.notifications_command,
        notification_bell=args.notification_bell,
        verbose=args.verbose,
        show_spinner=args.spinner,
        render_markdown=args.markdown,
    )

    return io, output_queue, input_queue


_TERMINAL_RESET = (
    "\x1b[?1000l\x1b[?1003l\x1b[?1015l\x1b[?1006l"
    "\x1b[<u"
    "\x1b[?1049l"
    "\x1b[?25h"
)

_terminal_restore_done = False


def _restore_terminal_safety() -> None:
    """Best-effort reset of terminal modes after a TUI crash or abnormal exit.

    Writes fixed reset sequences (mouse reporting off, Kitty keyboard protocol
    off, alternate screen off, cursor visible) to ``sys.__stdout__`` — the real
    terminal, not Textual's captured stream — so a crashed TUI cannot leave the
    terminal printing mouse-report garbage. Idempotent (one write per TUI
    session, rearmed on each launch) and TTY-guarded; swallows all errors.
    """
    global _terminal_restore_done

    if _terminal_restore_done:
        return

    _terminal_restore_done = True

    try:
        stdout = sys.__stdout__
        if stdout is None or not callable(getattr(stdout, "isatty", None)):
            return

        if not stdout.isatty():
            return

        stdout.write(_TERMINAL_RESET)
        stdout.flush()
        _drain_stdin()
    except Exception:
        pass


def _drain_stdin() -> None:
    """Best-effort discard of pending keyboard input (Windows only).

    Bytes typed while the TUI was dying would otherwise be consumed by the
    shell. Skipped silently where ``msvcrt`` is unavailable (documented
    limitation).
    """
    try:
        import msvcrt

        while msvcrt.kbhit():
            msvcrt.getwch()
    except Exception:
        pass


async def launch_tui(coder, output_queue, input_queue, args):
    """Launch the TUI application.

    Args:
        coder: Initialized Coder instance
        output_queue: Queue for output messages
        input_queue: Queue for input messages

    Returns:
        Exit code from TUI
    """
    # Prepare tqdm and multiprocessing before the TUI captures stdout/stderr
    # (fileno() == -1), so later subprocesses can still spawn (see helpers below).
    _pin_tqdm_lock()
    _pre_start_resource_tracker()

    # Crash-safe terminal restore: armed before the TUI runs so even an
    # abnormal exit (crash, kill, unhandled exception) leaves the terminal
    # with mouse reporting and alternate screen OFF. Both the finally below
    # and atexit invoke it; the routine itself is idempotent per session.
    global _terminal_restore_done
    _terminal_restore_done = False
    atexit.register(_restore_terminal_safety)

    worker = None
    return_code = 0
    try:
        worker = CoderWorker(coder, output_queue, input_queue)
        app = TUI(worker, output_queue, input_queue, args)

        # Set weak reference to TUI app on the coder instance
        coder.tui = weakref.ref(app)

        if args.headless:
            print("cecli started in --headless mode, use ^C to exit...", flush=True)

        return_code = await app.run_async(headless=bool(args.headless))
        return_code = return_code if return_code else 0
    finally:
        if worker:
            worker.stop()
        _restore_terminal_safety()

    # After clean shutdown, check if a reload was signaled
    # by the worker thread (ReloadProgramSignal caught in _async_run)
    if worker and getattr(worker, "_reload_signal", False):
        raise ReloadProgramSignal(
            "Reloading program configuration after TUI exit", from_coder=worker.coder
        )

    return return_code


def _pin_tqdm_lock():
    """Pin tqdm's class lock to a plain threading.RLock before the TUI starts.

    The Textual TUI redirects stdout/stderr to capture streams whose fileno()
    returns -1. tqdm's first use builds a multiprocessing.RLock whose resource
    tracker subprocess then fails with "ValueError: bad value(s) in fds_to_keep".
    Scoped to the TUI launch path so non-TUI runs keep tqdm's default lock.
    This makes the /help command work as intended.
    """
    try:
        import threading

        import tqdm.std

        tqdm.std.tqdm.set_lock(threading.RLock())
    except Exception:
        pass


def _pre_start_resource_tracker():
    """Start multiprocessing's resource tracker before the TUI captures stdout/stderr.

    The Textual TUI replaces ``sys.stdout``/``sys.stderr`` with capture streams whose
    ``fileno()`` returns ``-1``. ``multiprocessing`` launches a resource tracker
    subprocess through those fds, so starting it after the swap makes ``spawnv_passfds``
    raise ``"ValueError: bad value(s) in fds_to_keep"``. Starting it while the real fds
    are still present lets forked workers (e.g. the ``ProcessPoolExecutor`` behind /voice)
    register locks and semaphores without re-launching the tracker.
    """
    try:
        import multiprocessing.resource_tracker as resource_tracker

        resource_tracker.ensure_running()
    except Exception:
        pass
