"""Filesystem command handlers for the approvals effect model.

Handlers resolve command operands into absolute paths and record the effect a
command would have. They never touch the filesystem: the shell resolver owns
quoting, expansion, and glob handling.
"""

from cecli.helpers.approvals.effects.filesystem.archives import (
    tar,
    unzip_archive,
    zip_archive,
)
from cecli.helpers.approvals.effects.filesystem.mutations import (
    FIND_EXEC_KINDS,
    XARGS_VALUE_FLAGS,
    change_mode,
    change_owner,
    find,
    link,
    remove,
    shred,
    tee,
    truncate_file,
    xargs,
)
from cecli.helpers.approvals.effects.filesystem.storage import (
    MKFS_COMMANDS,
    PARTITION_COMMANDS,
    SAFE_DD_DEVICES,
    disk_dump,
    make_filesystem,
    partition_disk,
    wipe_filesystem,
)
from cecli.helpers.approvals.effects.filesystem.transfers import (
    copy,
    install,
    move,
    rsync,
)

__all__ = [
    "FIND_EXEC_KINDS",
    "MKFS_COMMANDS",
    "PARTITION_COMMANDS",
    "SAFE_DD_DEVICES",
    "XARGS_VALUE_FLAGS",
    "change_mode",
    "change_owner",
    "copy",
    "disk_dump",
    "find",
    "install",
    "link",
    "make_filesystem",
    "move",
    "partition_disk",
    "remove",
    "rsync",
    "shred",
    "tar",
    "tee",
    "truncate_file",
    "unzip_archive",
    "wipe_filesystem",
    "xargs",
    "zip_archive",
]
