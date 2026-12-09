"""Archive command handlers: tar, zip, unzip."""

from typing import List

from cecli.helpers.approvals.effects.filesystem.common import (
    _path_effects,
    _split_attached_values,
)
from cecli.helpers.approvals.effects.flags import parse
from cecli.helpers.approvals.effects.model import Effect, EvalContext
from cecli.helpers.approvals.effects.registry import handler
from cecli.helpers.approvals.effects.vocabulary import FS_ARCHIVE_READ, FS_ARCHIVE_WRITE
from cecli.helpers.approvals.shell.resolve import ResolvedCommand


@handler("tar")
def tar(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Read archive inputs on create and write extraction targets."""
    args = parse(
        command.argv[1:],
        value_flags={
            "--directory",
            "--exclude",
            "--exclude-from",
            "--file",
            "--files-from",
            "--group",
            "--mode",
            "--mtime",
            "--owner",
            "--transform",
        },
        short_value_flags={"-C", "-H", "-I", "-K", "-L", "-N", "-T", "-V", "-X", "-b", "-f"},
    )
    archive = args.value("-f") or args.value("--file")
    operands = list(args.operands)

    if args.has("-c", "--create"):
        members = operands

        if archive is None and len(members) > 1:
            archive = members.pop(0)

        return _path_effects(FS_ARCHIVE_READ, members, command, ctx, {"archive": archive})

    if args.has("-x", "--extract", "--get"):
        destination = args.value("-C") or args.value("--directory") or "."

        return _path_effects(FS_ARCHIVE_WRITE, [destination], command, ctx, {"archive": archive})

    return []


@handler("zip")
def zip_archive(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Read the inputs zipped into an archive."""
    argv = _split_attached_values(command.argv[1:], {"P", "b", "i", "n", "s", "t", "x"})
    args = parse(
        argv,
        value_flags={"--exclude", "--include", "--password", "--suffix"},
        short_value_flags={"-D", "-P", "-T", "-b", "-i", "-j", "-n", "-s", "-t", "-x"},
    )
    operands = list(args.operands)

    if len(operands) < 2:
        return []

    archive, members = operands[0], operands[1:]

    return _path_effects(FS_ARCHIVE_READ, members, command, ctx, {"archive": archive})


@handler("unzip")
def unzip_archive(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Write an archive's extracted destination."""
    argv = _split_attached_values(command.argv[1:], {"I", "O", "P", "d", "x"})
    args = parse(
        argv,
        value_flags={"--directory", "--exclude"},
        short_value_flags={"-I", "-O", "-P", "-d", "-x"},
    )
    operands = list(args.operands)
    listing = args.has("-l", "-t", "-v", "-p", "-Z")

    if not operands or listing:
        return []

    archive = operands[0]
    destination = args.value("-d") or args.value("--directory") or "."

    return _path_effects(FS_ARCHIVE_WRITE, [destination], command, ctx, {"archive": archive})
