"""Shared constants and path/taint/argument helpers for chaining rules."""

import os
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple

from cecli.helpers.approvals.effects import paths
from cecli.helpers.approvals.effects.model import EvalContext
from cecli.helpers.approvals.shell.resolve import ResolvedCommand

COMPROMISE_CATEGORY = "compromise"
REMOTE_CATEGORY = "remote"
FILE_PROPAGATORS = {"mv", "cp", "ln", "install"}


def group_by_pipeline(commands: Sequence[ResolvedCommand]) -> List[List[ResolvedCommand]]:
    groups: Dict[int, List[ResolvedCommand]] = defaultdict(list)
    order: List[int] = []

    for cmd in commands:
        pid = cmd.pipeline_id

        if pid not in groups:
            order.append(pid)

        groups[pid].append(cmd)

    return [groups[pid] for pid in order]


def norm_key(path: Path) -> str:
    return os.path.normpath(str(path)).replace("\\", "/")


def is_path_tainted(path: Path, tainted_files: Set[str], tainted_dirs: Set[str]) -> bool:
    key = norm_key(path)

    if key in tainted_files or key in tainted_dirs:
        return True

    for directory in tainted_dirs:
        if paths.is_within(path, Path(directory)):
            return True

    return False


def stdout_redirect_targets(
    cmd: ResolvedCommand,
    ctx: EvalContext,
    overwrite_only: bool = False,
) -> List[Path]:
    targets: List[Path] = []

    for redirect in cmd.redirects:
        if redirect.target is None:
            continue

        if overwrite_only and redirect.op != ">":
            continue

        if not overwrite_only and not redirect.op.startswith(">"):
            continue

        resolved = paths.resolve_path(redirect.target.value, cmd.cwd, ctx)

        if resolved is not None:
            targets.append(resolved)

    return targets


def apply_local_untaint(cmd: ResolvedCommand, ctx: EvalContext, tainted_files: Set[str]) -> None:
    for target in stdout_redirect_targets(cmd, ctx, overwrite_only=True):
        tainted_files.discard(norm_key(target))


def split_copy_args(
    args: Sequence[str],
    cwd: Path,
    ctx: EvalContext,
) -> Tuple[List[Path], Optional[Path], List[Path]]:
    value_flags = {"-t", "--target-directory", "-m", "-o", "-g", "-S", "--suffix"}
    dst_dir: Optional[Path] = None
    positional: List[Path] = []
    index = 0

    while index < len(args):
        arg = args[index]

        if arg == "--":
            index += 1
            break

        if arg in {"-t", "--target-directory"} and index + 1 < len(args):
            dst_dir = paths.resolve_path(args[index + 1], cwd, ctx)
            index += 2
            continue

        if arg.startswith("--target-directory="):
            dst_dir = paths.resolve_path(arg.split("=", 1)[1], cwd, ctx)
            index += 1
            continue

        if arg in value_flags and index + 1 < len(args):
            index += 2
            continue

        if arg.startswith("-"):
            index += 1
            continue

        resolved = paths.resolve_path(arg, cwd, ctx)

        if resolved is not None:
            positional.append(resolved)

        index += 1

    while index < len(args):
        resolved = paths.resolve_path(args[index], cwd, ctx)

        if resolved is not None:
            positional.append(resolved)

        index += 1

    return positional, dst_dir, positional


def python_inline_code(cmd: ResolvedCommand) -> Optional[str]:
    if cmd.name not in {"python", "python2", "python3"}:
        return None

    args = cmd.argv[1:]

    for index, arg in enumerate(args):
        if arg == "-c" and index + 1 < len(args):
            return args[index + 1]

    return None
