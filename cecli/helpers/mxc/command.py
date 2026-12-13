"""Wrapping shell commands for MXC execution."""

import os

from .config import parse_mxc_config
from .executor import executor_invocation, find_executor
from .request import (
    Runtime,
    inject_command,
    load_request,
    prune_stale_request_files,
    substitute_root,
    validate_request,
    write_request_file,
)
from .util import cache_get, project_root

_PENDING_ATTR = "_mxc_request_file"
_RUNTIME_ATTR = "_mxc_runtime"


def validate_mxc_config(coder) -> None:
    """Validate an enabled MXC config and resolve its executor and request.

    No-op when MXC is disabled. Raises :class:`MxcError` with an actionable
    message when enabled and misconfigured.
    """
    config = parse_mxc_config(getattr(coder, "security_config", None))

    if config is None:
        return

    get_runtime(coder, config)


def wrap_command(coder, command, interactive=False):
    """Return a command string that runs ``command`` inside MXC.

    When MXC is disabled the command is returned unchanged. Interactive
    commands bypass the sandbox with a visible notice because they need a
    real TTY and often host access.
    """
    wrapped, request_file = wrap_command_with_request(coder, command, interactive=interactive)

    if request_file is not None:
        setattr(coder, _PENDING_ATTR, request_file)

    return wrapped


def wrap_command_with_request(coder, command, interactive=False, env=None):
    """Return ``(wrapped_command, request_file)`` without touching coder state.

    Callers are responsible for calling :func:`cleanup_request_file` on the
    returned ``request_file`` once the subprocess finishes.
    """
    config = parse_mxc_config(getattr(coder, "security_config", None))

    if config is None:
        return command, None

    if interactive:
        notify(coder, "MXC sandbox bypassed: interactive commands run on the host.")
        return command, None

    runtime = get_runtime(coder, config)
    request = inject_command(runtime.request, command, runtime.root, env=env)
    request_file = write_request_file(coder, request)

    return executor_invocation(runtime.executable, request_file), request_file


def take_request_file(coder):
    """Return and forget the request file created by the last ``wrap_command``."""
    path = cache_get(coder, _PENDING_ATTR, None)

    try:
        setattr(coder, _PENDING_ATTR, None)
    except AttributeError:
        pass

    return path


def cleanup_request_file(path) -> None:
    """Best-effort removal of a request file."""
    if not path:
        return

    try:
        os.unlink(path)
    except OSError:
        pass


def notify(coder, message):
    io = getattr(coder, "io", None)
    tool_output = getattr(io, "tool_output", None)

    if callable(tool_output):
        tool_output(f"\u26a0\ufe0f {message}", type="tool-result")


def get_runtime(coder, config) -> Runtime:
    runtime = cache_get(coder, _RUNTIME_ATTR, None)

    if runtime is not None:
        return runtime

    executable = find_executor(config.executable)
    root = project_root(coder)
    request = substitute_root(load_request(coder, config), root)

    validate_request(request)

    runtime = Runtime(executable=executable, request=request, root=root)

    try:
        setattr(coder, _RUNTIME_ATTR, runtime)
    except AttributeError:
        pass

    prune_stale_request_files(coder)

    return runtime
