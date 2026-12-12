"""Filesystem gates derived from the MXC request policy."""

import os
from collections.abc import Mapping
from dataclasses import dataclass

from .config import parse_mxc_config
from .errors import MxcError
from .request import load_request, substitute_root
from .util import cache_get, is_within, norm_path, project_root

_FS_POLICY_ATTR = "_mxc_filesystem_policy"
_UNSET = object()


@dataclass(frozen=True)
class FilesystemPolicy:
    """Resolved filesystem gates from an MXC request."""

    readwrite: tuple[str, ...]
    readonly: tuple[str, ...]
    denied: tuple[str, ...]


def check_read(coder, path) -> None:
    """Raise :class:`MxcError` when the MXC policy forbids reading ``path``.

    No-op when MXC is disabled or the request has no ``filesystem`` section.
    """
    check_filesystem_access(coder, path, write=False)


def check_write(coder, path) -> None:
    """Raise :class:`MxcError` when the MXC policy forbids writing ``path``.

    Writes require an entry in ``filesystem.readwritePaths``; ``readonlyPaths``
    entries remain writable only if they are also readwrite.
    """
    check_filesystem_access(coder, path, write=True)


def check_filesystem_access(coder, path, write) -> None:
    if not path:
        return

    policy = filesystem_policy(coder)

    if policy is None:
        return

    target = tool_path(coder, path)

    if is_within(target, policy.denied):
        raise MxcError(f"MXC filesystem policy denies access to '{path}'.")

    if write:
        allowed = policy.readwrite
    else:
        allowed = policy.readwrite + policy.readonly

    if is_within(target, allowed):
        return

    if write:
        raise MxcError(
            f"MXC filesystem policy does not allow writing '{path}'. Add it to "
            "filesystem.readwritePaths."
        )

    raise MxcError(
        f"MXC filesystem policy does not allow reading '{path}'. Add it to "
        "filesystem.readonlyPaths or filesystem.readwritePaths."
    )


def filesystem_policy(coder):
    cached = cache_get(coder, _FS_POLICY_ATTR, _UNSET)

    if cached is not _UNSET:
        return cached

    config = parse_mxc_config(getattr(coder, "security_config", None))

    policy = None

    if config is not None:
        root = project_root(coder)
        request = substitute_root(load_request(coder, config), root)
        filesystem = request.get("filesystem")

        if filesystem is not None:
            if not isinstance(filesystem, Mapping):
                raise MxcError("MXC request field 'filesystem' must be an object.")

            policy = FilesystemPolicy(
                readwrite=resolve_policy_paths(filesystem.get("readwritePaths"), root),
                readonly=resolve_policy_paths(filesystem.get("readonlyPaths"), root),
                denied=resolve_policy_paths(filesystem.get("deniedPaths"), root),
            )

    try:
        setattr(coder, _FS_POLICY_ATTR, policy)
    except AttributeError:
        pass

    return policy


def resolve_policy_paths(entries, root):
    if entries is None:
        return ()

    if not isinstance(entries, (list, tuple)):
        raise MxcError("MXC filesystem paths must be an array of strings.")

    resolved = []

    for entry in entries:
        if not isinstance(entry, str):
            raise MxcError("MXC filesystem paths must be strings.")

        expanded = os.path.expanduser(entry)

        if not os.path.isabs(expanded):
            expanded = os.path.join(root, expanded)

        resolved.append(norm_path(expanded))

    return tuple(resolved)


def tool_path(coder, path):
    try:
        abs_path = coder.abs_root_path(path)
    except (AttributeError, TypeError):
        abs_path = os.path.expanduser(path)

        if not os.path.isabs(abs_path):
            abs_path = os.path.join(project_root(coder), abs_path)

    return norm_path(abs_path)
