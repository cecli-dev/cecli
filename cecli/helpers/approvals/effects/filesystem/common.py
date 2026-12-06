"""Shared helpers for filesystem command effect handlers."""

import re
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

from cecli.helpers.approvals.effects import paths
from cecli.helpers.approvals.effects.model import Effect, EvalContext
from cecli.helpers.approvals.effects.vocabulary import FS_DELETE, FS_SHRED
from cecli.helpers.approvals.shell.resolve import ResolvedCommand


def _delete_effects(
    operands: Sequence[str],
    command: ResolvedCommand,
    ctx: EvalContext,
    recursive: bool,
    force: bool,
) -> List[Effect]:
    """Build delete effects carrying recursive and force attributes."""
    return _path_effects(
        FS_DELETE, operands, command, ctx, {"recursive": recursive, "force": force}
    )


def _shred_effects(
    operands: Sequence[str], command: ResolvedCommand, ctx: EvalContext, recursive: bool
) -> List[Effect]:
    """Build shred effects."""
    return _path_effects(FS_SHRED, operands, command, ctx, {"recursive": recursive})


def _path_effects(
    kind: str,
    operands: Sequence[str],
    command: ResolvedCommand,
    ctx: EvalContext,
    attributes: dict,
) -> List[Effect]:
    """Resolve each operand and emit one effect per resolvable path."""
    effects: List[Effect] = []

    for operand in operands:
        target = paths.resolve_path(operand, command.cwd, ctx, glob_ok=True)

        if target is None:
            continue

        effects.append(
            Effect(kind, command=command.name, target=target, attributes=dict(attributes))
        )

    return effects


def _device_effects(
    kind: str, operands: Sequence[str], command: ResolvedCommand, ctx: EvalContext
) -> List[Effect]:
    """Emit disk effects for device operands and skip unresolvable ones."""
    return _path_effects(kind, operands, command, ctx, {})


def _split_attached_values(argv: Sequence[str], letters: set) -> List[str]:
    """Split attached short-option values such as ``-m644`` into two tokens."""
    result: List[str] = []

    for token in argv:
        if len(token) > 2 and token[0] == "-" and token[1] != "-" and token[1] in letters:
            result.extend([token[:2], token[2:]])
        else:
            result.append(token)

    return result


def _transfer_operands(args) -> Tuple[List[str], Optional[str]]:
    """Return copy/move sources and destination from parsed arguments."""
    operands = list(args.operands)
    target_dir = args.value("--target-directory") or args.value("-t")

    if target_dir is not None:
        return operands, target_dir

    if len(operands) < 2:
        return [], None

    return operands[:-1], operands[-1]


def _resolved_or_text(value: Optional[str], command: ResolvedCommand, ctx: EvalContext):
    """Resolve a destination path, falling back to the literal operand text."""
    if value is None:
        return None

    target = paths.resolve_path(value, command.cwd, ctx, glob_ok=True)

    return target if target is not None else value


def _remote_or_path(
    value: str, remote: bool, command: ResolvedCommand, ctx: EvalContext
) -> Optional[Path]:
    """Resolve a local operand and leave remote operands without a target."""
    if remote:
        return None

    return paths.resolve_path(value, command.cwd, ctx, glob_ok=True)


def _is_remote(value: str) -> bool:
    """Whether an rsync operand names a remote host."""
    if value.startswith(("rsync://", "ssh://")) or "::" in value:
        return True

    if re.match(r"[A-Za-z]:[\\/]", value):
        return False

    return ":" in value.split("/", 1)[0]


def _append_once(values: List[str], value: str) -> None:
    """Append a value only when absent, preserving detection order."""
    if value not in values:
        values.append(value)


def _basename(value: str) -> str:
    """Return a lowercase command basename for either path separator."""
    return value.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].lower()
