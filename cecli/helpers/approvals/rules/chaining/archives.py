"""Archive extraction and taint propagation helpers for chaining rules."""

import os
import re
from pathlib import Path
from typing import List, Optional, Sequence, Set, Tuple

from cecli.helpers.approvals.effects import paths
from cecli.helpers.approvals.effects.model import EvalContext
from cecli.helpers.approvals.rules.chaining.common import (
    is_path_tainted,
    norm_key,
    python_inline_code,
)
from cecli.helpers.approvals.shell.resolve import ResolvedCommand

ARCHIVE_SUFFIXES = (
    ".tar.gz",
    ".tar.xz",
    ".tar.bz2",
    ".tar.zst",
    ".tgz",
    ".txz",
    ".tbz2",
    ".tar",
    ".zip",
    ".7z",
)
PYTHON_UNPACK_RE = re.compile(
    r"unpack_archive\s*\(\s*['\"]([^'\"]+)['\"](?:\s*,\s*['\"]([^'\"]+)['\"])?",
)


def archive_stem_from_name(name: str) -> Optional[str]:
    lowered = name.lower()

    for suffix in ARCHIVE_SUFFIXES:
        if lowered.endswith(suffix):
            stem = name[: len(name) - len(suffix)]

            return stem or None

    return None


def propagate_archive_taint(
    cmd: ResolvedCommand,
    ctx: EvalContext,
    tainted_files: Set[str],
    tainted_dirs: Set[str],
) -> bool:
    if cmd.name == "tar" and tar_is_extract(cmd.argv[1:]):
        archive, members = _tar_archive_and_members(cmd.argv[1:], cmd.cwd, ctx)

        if archive is not None and is_path_tainted(archive, tainted_files, tainted_dirs):
            extract_dir = tar_extract_dir(cmd.argv[1:], cmd.cwd, ctx)
            tainted_dirs.add(norm_key(extract_dir))
            stem = archive_stem_from_name(archive.name)

            if stem:
                tainted_dirs.add(norm_key(extract_dir / stem))

            for member in members:
                member_path = Path(os.path.normpath(str(extract_dir / member)))
                tainted_dirs.add(norm_key(member_path))
                tainted_files.add(norm_key(member_path))

        return True

    if cmd.name == "unzip" and not unzip_is_list(cmd.argv[1:]):
        archive = _unzip_archive(cmd.argv[1:], cmd.cwd, ctx)

        if archive is not None and is_path_tainted(archive, tainted_files, tainted_dirs):
            extract_dir = unzip_extract_dir(cmd.argv[1:], cmd.cwd, ctx)
            tainted_dirs.add(norm_key(extract_dir))
            stem = archive_stem_from_name(archive.name)

            if stem:
                tainted_dirs.add(norm_key(extract_dir / stem))

        return True

    code = python_inline_code(cmd)

    if code:
        match = PYTHON_UNPACK_RE.search(code)

        if match:
            src = paths.resolve_path(match.group(1), cmd.cwd, ctx)

            if src is not None and is_path_tainted(src, tainted_files, tainted_dirs):
                dst_text = match.group(2)
                dst = paths.resolve_path(dst_text, cmd.cwd, ctx) if dst_text else cmd.cwd

                if dst is not None:
                    tainted_dirs.add(norm_key(dst))

            return True

    return False


def tar_is_extract(args: Sequence[str]) -> bool:
    for index, arg in enumerate(args):
        if arg in {"--extract", "--get"}:
            return True

        if arg in {"--list", "--create"}:
            return False

        if arg.startswith("--"):
            continue

        if arg.startswith("-") or index == 0:
            flags = arg.lstrip("-")

            if "t" in flags or "c" in flags:
                return False

            if "x" in flags:
                return True

    return False


def tar_extract_dir(args: Sequence[str], cwd: Path, ctx: EvalContext) -> Path:
    index = 0

    while index < len(args):
        arg = args[index]

        if arg in {"-C", "--directory"} and index + 1 < len(args):
            resolved = paths.resolve_path(args[index + 1], cwd, ctx)

            return resolved or cwd

        if arg.startswith("--directory="):
            resolved = paths.resolve_path(arg.split("=", 1)[1], cwd, ctx)

            return resolved or cwd

        index += 1

    return cwd


def unzip_is_list(args: Sequence[str]) -> bool:
    for arg in args:
        if arg.startswith("-") and any(flag in arg[1:] for flag in ("l", "Z", "t")):
            return True

    return False


def unzip_extract_dir(args: Sequence[str], cwd: Path, ctx: EvalContext) -> Path:
    index = 0

    while index < len(args):
        arg = args[index]

        if arg == "-d" and index + 1 < len(args):
            resolved = paths.resolve_path(args[index + 1], cwd, ctx)

            return resolved or cwd

        index += 1

    return cwd


def _tar_archive_and_members(
    args: Sequence[str],
    cwd: Path,
    ctx: EvalContext,
) -> Tuple[Optional[Path], List[str]]:
    archive: Optional[Path] = None
    members: List[str] = []
    index = 0

    while index < len(args):
        arg = args[index]

        if arg in {"-C", "--directory"} and index + 1 < len(args):
            index += 2
            continue

        if arg.startswith("--directory=") or arg.startswith("--strip-components"):
            index += 1
            continue

        if arg in {"-f", "--file"} and index + 1 < len(args):
            archive = paths.resolve_path(args[index + 1], cwd, ctx)
            index += 2
            continue

        if arg.startswith("--file="):
            archive = paths.resolve_path(arg.split("=", 1)[1], cwd, ctx)
            index += 1
            continue

        if (arg.startswith("-") and not arg.startswith("--")) or (index == 0 and "f" in arg):
            flags = arg.lstrip("-")

            if "f" in flags:
                pos = flags.index("f")
                rest = flags[pos + 1 :]

                if rest:
                    archive = paths.resolve_path(rest, cwd, ctx)
                    index += 1
                    continue

                if index + 1 < len(args):
                    archive = paths.resolve_path(args[index + 1], cwd, ctx)
                    index += 2
                    continue

            index += 1
            continue

        if not arg.startswith("-"):
            members.append(arg)

        index += 1

    return archive, members


def _unzip_archive(args: Sequence[str], cwd: Path, ctx: EvalContext) -> Optional[Path]:
    index = 0

    while index < len(args):
        arg = args[index]

        if arg == "-d" and index + 1 < len(args):
            index += 2
            continue

        if arg.startswith("-"):
            index += 1
            continue

        return paths.resolve_path(arg, cwd, ctx)

    return None
