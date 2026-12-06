"""Disk and storage device handlers: dd, mkfs, wipefs, partition tools."""

from typing import List, Optional, Sequence

from cecli.helpers.approvals.effects import paths
from cecli.helpers.approvals.effects.filesystem.common import _basename, _device_effects
from cecli.helpers.approvals.effects.flags import parse
from cecli.helpers.approvals.effects.model import Effect, EvalContext
from cecli.helpers.approvals.effects.registry import handler
from cecli.helpers.approvals.effects.vocabulary import (
    DISK_ERASE,
    DISK_PARTITION,
    DISK_WRITE,
    FS_WRITE,
)
from cecli.helpers.approvals.shell.resolve import ResolvedCommand

MKFS_COMMANDS = (
    "mkfs",
    "mkfs.bfs",
    "mkfs.btrfs",
    "mkfs.cramfs",
    "mkfs.exfat",
    "mkfs.ext2",
    "mkfs.ext3",
    "mkfs.ext4",
    "mkfs.f2fs",
    "mkfs.fat",
    "mkfs.jfs",
    "mkfs.minix",
    "mkfs.msdos",
    "mkfs.ntfs",
    "mkfs.reiserfs",
    "mkfs.udf",
    "mkfs.vfat",
    "mkfs.xfs",
    "mke2fs",
    "mkdosfs",
    "mkntfs",
)

PARTITION_COMMANDS = ("cfdisk", "fdisk", "gdisk", "parted", "sfdisk", "sgdisk")

SAFE_DD_DEVICES = {"full", "null", "stderr", "stdout", "zero"}


@handler("dd")
def disk_dump(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Map dd's output operand onto a device or file write."""
    output = _dd_output(command.argv[1:])

    if not output or output == "-" or _is_safe_device(output):
        return []

    target = paths.resolve_path(output, command.cwd, ctx, glob_ok=True)

    if target is None:
        return []

    kind = DISK_WRITE if output.startswith("/dev/") else FS_WRITE

    return [Effect(kind, command=command.name, target=target)]


@handler(*MKFS_COMMANDS)
def make_filesystem(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Erase the devices named to mkfs unless its dry-run flag is set."""
    args = parse(
        command.argv[1:],
        value_flags={"--fs-type", "--label", "--type"},
        short_value_flags={"-L", "-t"},
    )

    if args.has("-n", "--dry-run", "-V", "--version", "--help"):
        return []

    return _device_effects(DISK_ERASE, args.operands, command, ctx)


@handler("wipefs")
def wipe_filesystem(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Wipe signatures only when wipefs is told to act."""
    args = parse(
        command.argv[1:],
        value_flags={"--offset", "--output", "--type"},
        short_value_flags={"-o", "-t"},
    )

    if not args.has("-a", "--all"):
        return []

    return _device_effects(DISK_ERASE, args.operands, command, ctx)


@handler(*PARTITION_COMMANDS)
def partition_disk(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Record partitioning tools acting on their device operand."""
    args = parse(command.argv[1:])

    if command.name in {"fdisk", "sfdisk"} and args.has("-l", "--list"):
        return []

    return _device_effects(DISK_PARTITION, args.operands[:1], command, ctx)


def _dd_output(argv: Sequence[str]) -> Optional[str]:
    """Return the last dd output operand value."""
    output = None

    for arg in argv:
        if arg.startswith("of="):
            output = arg[3:]

    return output


def _is_safe_device(value: str) -> bool:
    """Whether a dd output device discards or mirrors writes."""
    if not value.startswith("/dev/"):
        return False

    return _basename(value) in SAFE_DD_DEVICES
