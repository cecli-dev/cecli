"""Filesystem mutation handlers: delete, shred, find, mode/owner, truncate, tee, ln, xargs."""

from typing import List, Sequence, Tuple

from cecli.helpers.approvals.effects import paths
from cecli.helpers.approvals.effects.filesystem.common import (
    _append_once,
    _basename,
    _delete_effects,
    _path_effects,
    _shred_effects,
    _split_attached_values,
)
from cecli.helpers.approvals.effects.flags import parse
from cecli.helpers.approvals.effects.model import Effect, EvalContext
from cecli.helpers.approvals.effects.registry import handler
from cecli.helpers.approvals.effects.vocabulary import (
    FS_CHMOD,
    FS_CHOWN,
    FS_DELETE,
    FS_SHRED,
    FS_TRUNCATE,
    FS_WRITE,
)
from cecli.helpers.approvals.shell.resolve import ResolvedCommand

FIND_EXEC_KINDS = {
    "chgrp": FS_CHOWN,
    "chmod": FS_CHMOD,
    "chown": FS_CHOWN,
    "rm": FS_DELETE,
    "shred": FS_SHRED,
}

XARGS_VALUE_FLAGS = {
    "-E",
    "-I",
    "-L",
    "-P",
    "-a",
    "-d",
    "-n",
    "-s",
    "--arg-file",
    "--delimiter",
    "--eof",
    "--max-args",
    "--max-chars",
    "--max-lines",
    "--max-procs",
    "--process-slot-var",
    "--replace",
}


@handler("rm", "rmdir", "unlink")
def remove(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Delete operands, honouring recursive and force flags."""
    args = parse(command.argv[1:])
    recursive = command.name == "rm" and args.has("-r", "-R", "--recursive")
    force = command.name == "rm" and args.has("-f", "--force")

    return _delete_effects(args.operands, command, ctx, recursive, force)


@handler("shred")
def shred(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Shred operands, recursively when asked."""
    argv = _split_attached_values(command.argv[1:], {"n", "s"})
    args = parse(
        argv,
        value_flags={"--iterations", "--random-source", "--size"},
        short_value_flags={"-n", "-s"},
    )
    recursive = args.has("-r", "--recursive")

    return _shred_effects(args.operands, command, ctx, recursive)


@handler("find")
def find(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Map find's destructive expressions onto their effects."""
    search_paths, expression = _split_find(command.argv[1:])
    kinds = _find_kinds(expression)

    if not kinds:
        return []

    if not search_paths:
        search_paths = ["."]

    attributes = {"recursive": True, "filtered": False}
    attributes.update(_find_filter(expression))
    effects: List[Effect] = []

    for search_path in search_paths:
        target = paths.resolve_path(search_path, command.cwd, ctx, glob_ok=True)

        if target is None:
            continue

        for kind in kinds:
            effects.append(
                Effect(kind, command=command.name, target=target, attributes=dict(attributes))
            )

    return effects


@handler("chmod")
def change_mode(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Record chmod paths, skipping the mode expression."""
    argv = _split_attached_mode(command.argv[1:])
    args = parse(argv, value_flags={"--reference"})
    operands = list(args.operands)
    recursive = args.has("-R", "--recursive")

    if args.has("--reference"):
        mode = args.value("--reference")
        attributes = {"mode": mode, "recursive": recursive, "reference": True}
    else:
        if not operands:
            return []

        mode = operands.pop(0)
        attributes = {"mode": mode, "recursive": recursive}

    return _path_effects(FS_CHMOD, operands, command, ctx, attributes)


@handler("chown", "chgrp")
def change_owner(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Record ownership changes for every path operand."""
    args = parse(command.argv[1:], value_flags={"--from", "--reference"})
    operands = list(args.operands)
    recursive = args.has("-R", "--recursive")
    attributes = {"recursive": recursive}

    if not args.has("--reference"):
        if not operands:
            return []

        owner = operands.pop(0)
        key = "group" if command.name == "chgrp" else "owner"
        attributes[key] = owner

    return _path_effects(FS_CHOWN, operands, command, ctx, attributes)


@handler("truncate")
def truncate_file(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Truncate every operand."""
    argv = _split_attached_values(command.argv[1:], {"r", "s"})
    args = parse(
        argv,
        value_flags={"--reference", "--size"},
        short_value_flags={"-r", "-s"},
    )

    return _path_effects(FS_TRUNCATE, args.operands, command, ctx, {})


@handler("tee")
def tee(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Write each tee operand, marking appends."""
    args = parse(command.argv[1:])
    append = args.has("-a", "--append")
    operands = [operand for operand in args.operands if operand != "-"]

    return _path_effects(FS_WRITE, operands, command, ctx, {"append": append})


@handler("ln")
def link(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Write the link path, marking symbolic links."""
    argv = _split_attached_values(command.argv[1:], {"S", "t"})
    args = parse(
        argv,
        value_flags={"--suffix", "--target-directory"},
        short_value_flags={"-S", "-t"},
    )
    operands = list(args.operands)
    symlink = args.has("-s", "--symbolic")
    target_dir = args.value("-t") or args.value("--target-directory")
    effects: List[Effect] = []

    if target_dir is not None:
        directory = paths.resolve_path(target_dir, command.cwd, ctx, glob_ok=True)

        if directory is None:
            return []

        links = [str(directory / _basename(operand)) for operand in operands]
    else:
        if len(operands) < 2:
            return []

        links = [operands[-1]]

    for link_path in links:
        target = paths.resolve_path(link_path, command.cwd, ctx, glob_ok=True)

        if target is None:
            continue

        effects.append(
            Effect(FS_WRITE, command=command.name, target=target, attributes={"symlink": symlink})
        )

    return effects


@handler("xargs")
def xargs(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Reuse destructive handlers for xargs' trailing command."""
    trailing = _split_xargs(command.argv[1:])

    if not trailing:
        return []

    name = _basename(trailing[0])
    args = parse(trailing[1:])
    operands = list(args.operands)
    recursive = args.has("-r", "-R", "--recursive")

    if name == "rm":
        return _delete_effects(operands, command, ctx, recursive, args.has("-f", "--force"))

    if name == "shred":
        return _shred_effects(operands, command, ctx, recursive)

    if name == "chmod":
        if not operands:
            return []

        mode = operands.pop(0)

        return _path_effects(
            FS_CHMOD, operands, command, ctx, {"mode": mode, "recursive": recursive}
        )

    if name in {"chgrp", "chown"}:
        if not operands:
            return []

        owner = operands.pop(0)
        key = "group" if name == "chgrp" else "owner"

        return _path_effects(FS_CHOWN, operands, command, ctx, {"recursive": recursive, key: owner})

    return []


def _split_find(argv: Sequence[str]) -> Tuple[List[str], List[str]]:
    """Split find arguments into search paths and the expression that follows."""
    paths_args: List[str] = []
    index = 0

    while index < len(argv):
        token = argv[index]

        if token in {"(", "!", ")"} or token.startswith("-"):
            break

        paths_args.append(token)
        index += 1

    return paths_args, list(argv[index:])


def _find_kinds(expression: Sequence[str]) -> List[str]:
    """Collect destructive effect kinds from a find expression."""
    kinds: List[str] = []
    index = 0

    while index < len(expression):
        token = expression[index]

        if token == "-delete":
            _append_once(kinds, FS_DELETE)
        elif token in {"-exec", "-execdir", "-ok", "-okdir"} and index + 1 < len(expression):
            kind = FIND_EXEC_KINDS.get(_basename(expression[index + 1]))

            if kind is not None:
                _append_once(kinds, kind)

        index += 1

    return kinds


def _find_filter(expression: Sequence[str]) -> dict:
    """Record whether a find expression narrows its reach with a name test."""
    for index, token in enumerate(expression):
        if token in {"-name", "-iname"} and index + 1 < len(expression):
            return {"filtered": True, "name": expression[index + 1]}

    return {}


def _split_attached_mode(argv: Sequence[str]) -> List[str]:
    """Split an attached recursive mode such as ``-R755`` into two tokens."""
    result = list(argv)

    for index, token in enumerate(result):
        if not token.startswith("-R") or len(token) <= 2:
            continue

        value = token[2:]

        if not _looks_like_mode(value):
            continue

        result[index : index + 1] = ["-R", value]
        break

    return result


def _looks_like_mode(value: str) -> bool:
    """Whether text can be a chmod mode expression rather than more flags."""
    return bool(value) and (
        any(char.isdigit() for char in value) or any(operator in value for operator in "+=,-[]X")
    )


def _split_xargs(argv: Sequence[str]) -> List[str]:
    """Return xargs' trailing command and arguments, skipping its own flags."""
    index = 0

    while index < len(argv):
        token = argv[index]

        if token == "--":
            return list(argv[index + 1 :])

        if token.startswith("-") and token != "-":
            name = token.split("=", 1)[0]

            if name in XARGS_VALUE_FLAGS and "=" not in token:
                index += 2
            else:
                index += 1

            continue

        return list(argv[index:])

    return []
