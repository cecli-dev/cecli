"""Filesystem transfer handlers: mv, cp, install, rsync."""

from pathlib import Path
from typing import List

from cecli.helpers.approvals.effects import paths
from cecli.helpers.approvals.effects.filesystem.common import (
    _is_remote,
    _path_effects,
    _remote_or_path,
    _resolved_or_text,
    _split_attached_values,
    _transfer_operands,
)
from cecli.helpers.approvals.effects.flags import parse
from cecli.helpers.approvals.effects.model import Effect, EvalContext
from cecli.helpers.approvals.effects.registry import handler
from cecli.helpers.approvals.effects.vocabulary import (
    FS_CHMOD,
    FS_COPY,
    FS_DELETE,
    FS_MOVE,
    FS_WRITE,
)
from cecli.helpers.approvals.shell.resolve import ResolvedCommand


@handler("mv")
def move(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Move sources into their destination."""
    argv = _split_attached_values(command.argv[1:], {"S", "t"})
    args = parse(
        argv,
        value_flags={"--target-directory", "--suffix", "--backup"},
        short_value_flags={"-t", "-S"},
    )
    sources, destination = _transfer_operands(args)

    if not sources:
        return []

    destination_path = _resolved_or_text(destination, command, ctx)
    effects: List[Effect] = []

    for source in sources:
        target = paths.resolve_path(source, command.cwd, ctx, glob_ok=True)

        if target is None:
            continue

        effects.append(
            Effect(
                FS_MOVE,
                command=command.name,
                target=target,
                attributes={"destination": destination_path},
            )
        )

    return effects


@handler("cp")
def copy(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Copy sources into their destination."""
    argv = _split_attached_values(command.argv[1:], {"S", "t"})
    args = parse(
        argv,
        value_flags={"--target-directory", "--suffix", "--backup"},
        short_value_flags={"-t", "-S"},
    )
    sources, destination = _transfer_operands(args)

    if not sources:
        return []

    destination_path = _resolved_or_text(destination, command, ctx)
    recursive = args.has("-r", "-R", "-a", "--recursive", "--archive")
    effects: List[Effect] = []

    for source in sources:
        target = paths.resolve_path(source, command.cwd, ctx, glob_ok=True)

        if target is None:
            continue

        effects.append(
            Effect(
                FS_COPY,
                command=command.name,
                target=target,
                attributes={"destination": destination_path, "recursive": recursive},
            )
        )

    return effects


@handler("install")
def install(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Install copies files into place and optionally sets their mode."""
    argv = _split_attached_values(command.argv[1:], {"S", "g", "m", "o", "t"})
    args = parse(
        argv,
        value_flags={
            "--group",
            "--mode",
            "--owner",
            "--strip-program",
            "--suffix",
            "--target-directory",
        },
        short_value_flags={"-g", "-m", "-o", "-S", "-t"},
    )
    mode = args.value("-m") or args.value("--mode")
    operands = list(args.operands)

    if args.has("-d", "--directory"):
        effects = _path_effects(FS_WRITE, operands, command, ctx, {"directory": True})

        if mode:
            effects.extend(_path_effects(FS_CHMOD, operands, command, ctx, {"mode": mode}))

        return effects

    sources, destination = _transfer_operands(args)

    if not sources:
        return []

    destination_path = _resolved_or_text(destination, command, ctx)
    effects: List[Effect] = []

    for source in sources:
        target = paths.resolve_path(source, command.cwd, ctx, glob_ok=True)

        if target is None:
            continue

        effects.append(
            Effect(
                FS_COPY,
                command=command.name,
                target=target,
                attributes={"destination": destination_path},
            )
        )

    write_target = destination_path if isinstance(destination_path, Path) else None
    effects.append(Effect(FS_WRITE, command=command.name, target=write_target))

    if mode and write_target is not None:
        effects.append(
            Effect(FS_CHMOD, command=command.name, target=write_target, attributes={"mode": mode})
        )

    return effects


@handler("rsync")
def rsync(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Copy sources to a destination and delete its extras when asked."""
    args = parse(
        command.argv[1:],
        value_flags={
            "--address",
            "--backup-dir",
            "--block-size",
            "--bwlimit",
            "--chmod",
            "--chown",
            "--compare-dest",
            "--compress-level",
            "--copy-dest",
            "--exclude",
            "--exclude-from",
            "--files-from",
            "--filter",
            "--groupmap",
            "--include",
            "--include-from",
            "--link-dest",
            "--log-file",
            "--max-size",
            "--min-size",
            "--out-format",
            "--partial-dir",
            "--password-file",
            "--port",
            "--protocol",
            "--rsh",
            "--rsync-path",
            "--suffix",
            "--temp-dir",
            "--timeout",
            "--usermap",
        },
        short_value_flags={"-B", "-M", "-T", "-e", "-f"},
    )
    operands = list(args.operands)

    if len(operands) < 2:
        return []

    sources = operands[:-1]
    destination = operands[-1]
    destination_remote = _is_remote(destination)
    destination_target = _remote_or_path(destination, destination_remote, command, ctx)
    effects: List[Effect] = []

    for source in sources:
        source_remote = _is_remote(source)
        target = _remote_or_path(source, source_remote, command, ctx)
        effects.append(
            Effect(
                FS_COPY,
                command=command.name,
                target=target,
                attributes={
                    "destination": destination_target,
                    "remote": source_remote or destination_remote,
                },
            )
        )

    if args.has(
        "--delete",
        "--delete-after",
        "--delete-before",
        "--delete-during",
        "--delete-excluded",
    ):
        effects.append(
            Effect(
                FS_DELETE,
                command=command.name,
                target=destination_target if not destination_remote else None,
                attributes={"recursive": True, "remote": destination_remote},
            )
        )

    return effects
