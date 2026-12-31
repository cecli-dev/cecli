"""Loading, injecting, and persisting MXC container requests."""

import hashlib
import json
import os
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass

from .errors import MxcError
from .executor import shell_command_line
from .util import deep_copy, project_root

_ROOT_TOKEN = "{root}"
_STALE_SECONDS = 3600


@dataclass(frozen=True)
class Runtime:
    """Resolved executor, request, and root, cached on the coder."""

    executable: str
    request: dict
    root: str


def load_request(coder, config) -> dict:
    if config.request is not None:
        return deep_copy(config.request)

    path = resolve_request_path(coder, config.request_path)

    try:
        with open(path, "r", encoding="utf-8") as handle:
            request = json.load(handle)
    except FileNotFoundError:
        raise MxcError(f"MXC request file not found: {path}") from None
    except json.JSONDecodeError as exc:
        raise MxcError(f"MXC request file is not valid JSON ({path}): {exc}") from None
    except OSError as exc:
        raise MxcError(f"Could not read MXC request file {path}: {exc}") from None

    if not isinstance(request, dict):
        raise MxcError(f"MXC request file must contain a JSON object: {path}")

    return request


def resolve_request_path(coder, request_path):
    path = os.path.expanduser(request_path)

    if os.path.isabs(path):
        return path

    return os.path.join(project_root(coder), path)


def validate_request(request):
    if not isinstance(request, Mapping):
        raise MxcError("MXC request must be a JSON object.")

    if not request.get("version"):
        raise MxcError("MXC request is missing the required 'version' field.")

    process = request.get("process", {})

    if process is not None and not isinstance(process, Mapping):
        raise MxcError("MXC request field 'process' must be an object.")

    process_env = (process or {}).get("env")

    if process_env is not None and not isinstance(process_env, list):
        raise MxcError("MXC request field 'process.env' must be a list of 'KEY=VALUE' strings.")

    filesystem = request.get("filesystem")

    if filesystem is not None and not isinstance(filesystem, Mapping):
        raise MxcError("MXC request field 'filesystem' must be an object.")


def substitute_root(value, root):
    """Replace ``{root}`` in every string value; leave other braces alone."""
    if isinstance(value, str):
        return value.replace(_ROOT_TOKEN, root)

    if isinstance(value, Mapping):
        return {key: substitute_root(item, root) for key, item in value.items()}

    if isinstance(value, list):
        return [substitute_root(item, root) for item in value]

    return value


def inject_command(request, command, root, env=None) -> dict:
    injected = deep_copy(request)

    process = injected.get("process")

    if not isinstance(process, dict):
        process = {}
        injected["process"] = process

    process["commandLine"] = shell_command_line(command)
    process.setdefault("cwd", root)

    if env:
        process_env = process.get("env")

        if process_env is None:
            # MXC uses ``env`` verbatim unless told to add it to the default environment.
            process["inheritDefaultEnv"] = True
            process_env = []

        kept = [entry for entry in process_env if str(entry).partition("=")[0] not in env]
        process["env"] = kept + [f"{key}={value}" for key, value in env.items()]

    return injected


def request_directory(coder) -> str:
    try:
        folder = coder.abs_root_path(coder.local_agent_folder("mxc"))
    except (AttributeError, TypeError):
        folder = os.path.join(project_root(coder), ".cecli", "temp", "mxc")

    try:
        os.makedirs(folder, exist_ok=True)
    except OSError as exc:
        raise MxcError(f"Could not create MXC request directory {folder}: {exc}") from None

    return folder


def write_request_file(coder, request) -> str:
    directory = request_directory(coder)
    payload = json.dumps(request, indent=2, sort_keys=True)
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
    path = os.path.join(directory, f"{digest}.json")
    temp_path = None

    try:
        descriptor, temp_path = tempfile.mkstemp(dir=directory, suffix=".tmp")

        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(payload)

        os.replace(temp_path, path)
    except OSError as exc:
        if temp_path:
            try:
                os.unlink(temp_path)
            except OSError:
                pass

        raise MxcError(f"Could not write MXC request file in {directory}: {exc}") from None

    return path


def prune_stale_request_files(coder):
    """Remove leftover request files from earlier sessions (best effort)."""
    try:
        directory = request_directory(coder)
        now = time.time()

        for name in os.listdir(directory):
            if not (name.endswith(".json") or name.endswith(".tmp")):
                continue

            path = os.path.join(directory, name)

            try:
                if now - os.path.getmtime(path) > _STALE_SECONDS:
                    os.unlink(path)
            except OSError:
                pass
    except (MxcError, OSError):
        pass
