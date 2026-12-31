"""Locating and invoking MXC platform executors."""

import json
import os
import platform
import shutil
import subprocess

from .errors import MxcError
from .util import quote

_EXECUTOR_NAMES = {
    "Windows": "wxc-exec.exe",
    "Linux": "lxc-exec",
    "Darwin": "mxc-exec-mac",
}

_ARCH_ALIASES = {
    "x86_64": "x64",
    "amd64": "x64",
    "x64": "x64",
    "aarch64": "arm64",
    "arm64": "arm64",
}


def executor_name() -> str:
    """Return the executor binary name for the current platform."""
    name = _EXECUTOR_NAMES.get(platform.system())

    if not name:
        raise MxcError(f"MXC has no known executor for platform {platform.system()!r}.")

    return name


def executor_arch() -> str:
    """Return the npm archive arch folder (``x64`` or ``arm64``)."""
    machine = platform.machine().lower()

    try:
        return _ARCH_ALIASES[machine]
    except KeyError:
        raise MxcError(f"MXC does not support architecture {machine!r}.") from None


def cache_root() -> str:
    """Directory where cecli stores downloaded MXC binaries."""
    return os.path.join(os.path.expanduser("~"), ".cecli", "mxc")


def cache_path(name=None) -> str:
    return os.path.join(cache_root(), executor_arch(), name or executor_name())


def find_executor(explicit) -> str:
    """Return the executor to invoke, preferring an explicit override.

    Search order: explicit path, ``PATH``, then cecli's downloaded cache.
    """
    if explicit:
        return os.path.expanduser(explicit)

    name = executor_name()
    candidates = [name]

    if name.endswith(".exe"):
        candidates.append(name[: -len(".exe")])
    else:
        candidates.append(name + ".exe")

    for candidate in candidates:
        found = shutil.which(candidate)

        if found:
            return found

    cached = cache_path(name)

    if os.path.isfile(cached):
        return cached

    raise MxcError(executor_missing_message(name))


def executor_missing_message(name) -> str:
    return (
        f"MXC is enabled but executor {name!r} was not found on PATH or in "
        f"{os.path.dirname(cache_path(name))}. Install MXC from "
        "https://github.com/microsoft/mxc, set mxc.executable to its full path, or "
        "enable mxc.bootstrap to download it automatically."
    )


def shell_command_line(command) -> str:
    if platform.system() == "Windows":
        # With /s, cmd.exe removes only the outer quotes and leaves the command's own.
        return f'cmd.exe /s /c "{command}"'

    return f"/bin/sh -c {quote(command)}"


def executor_error(stderr):
    """Return MXC's message when it could not run the command, else ``None``.

    The exit code alone cannot tell this apart from the command failing.
    """
    for line in reversed((stderr or "").splitlines()):
        if not line.startswith('{"error":'):
            continue

        try:
            error = json.loads(line)["error"]
        except json.JSONDecodeError:
            continue

        if isinstance(error, dict) and "code" in error:
            return error.get("message") or error["code"]

    return None


def executor_invocation(executable, request_file) -> str:
    if platform.system() == "Windows":
        return subprocess.list2cmdline([executable, request_file])

    return f"{quote(executable)} {quote(request_file)}"
