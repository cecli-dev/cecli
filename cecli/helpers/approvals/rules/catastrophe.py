"""Irreversible filesystem and machine destruction."""

from cecli.helpers.approvals.effects import vocabulary as v
from cecli.helpers.approvals.effects.model import (
    HOME_FOLDER,
    MACHINE_WIDE,
    OUTSIDE_WORKSPACE,
    PROJECT_ROOT,
    RAW_STORAGE,
    SYSTEM_TREE,
    Finding,
)
from cecli.helpers.approvals.effects.paths import is_within

CATEGORY = "catastrophe"

DELETE_KINDS = {v.FS_DELETE, v.FS_SHRED, v.FS_TRUNCATE}
MUTATE_KINDS = {v.FS_CHMOD, v.FS_CHOWN, v.FS_MOVE}
EXEMPT_OUTSIDE = ("Downloads", "tmp", ".cache", "Caches")


def evaluate(commands, effects, pipelines, ctx):
    findings = []

    for effect in effects:
        finding = _filesystem_finding(effect, ctx)

        if finding is not None:
            findings.append(finding)
            continue

        finding = _machine_finding(effect)

        if finding is not None:
            findings.append(finding)

    return findings


def _filesystem_finding(effect, ctx):
    if effect.kind in DELETE_KINDS:
        return _delete_finding(effect, ctx)

    if effect.kind == v.FS_ARCHIVE_READ:
        return _archive_finding(effect, ctx)

    if effect.kind in MUTATE_KINDS or effect.kind == v.FS_WRITE:
        return _mutate_finding(effect, ctx)

    return None


def _delete_finding(effect, ctx):
    if effect.get("filtered"):
        return None

    path_class = effect.path_class
    recursive = effect.recursive or effect.get("glob") or effect.kind == v.FS_SHRED

    if path_class in {SYSTEM_TREE, RAW_STORAGE}:
        if effect.target is None or recursive or _is_tree_root(effect.target, ctx):
            return _finding("machine/system-files-modify", effect, "deletes a system path")

    if path_class == PROJECT_ROOT and recursive:
        return _finding("work/project-delete", effect, "deletes the project root")

    if path_class == HOME_FOLDER:
        return _finding("machine/home-folder-modify", effect, "deletes a home folder")

    if path_class == MACHINE_WIDE and recursive:
        return _finding("machine/outside-home-delete", effect, "deletes a machine-wide folder")

    if path_class == OUTSIDE_WORKSPACE and recursive and _protected_outside(effect.target, ctx):
        return _finding(
            "machine/outside-workspace-delete",
            effect,
            "deletes a path outside the workspace",
        )

    if effect.target is not None and _is_ancestor(effect.target, ctx.project_root) and recursive:
        return _finding("work/project-delete", effect, "deletes an ancestor of the project")

    return None


def _archive_finding(effect, ctx):
    if effect.path_class in {HOME_FOLDER, PROJECT_ROOT}:
        return _finding("machine/home-folder-modify", effect, "archives a protected tree")

    return None


def _mutate_finding(effect, ctx):
    path_class = effect.path_class
    recursive = effect.recursive or effect.get("glob")

    if path_class == RAW_STORAGE:
        return _finding("machine/system-files-modify", effect, "modifies raw storage")

    if path_class == SYSTEM_TREE:
        if recursive or _is_tree_root(effect.target, ctx) or effect.kind == v.FS_WRITE:
            return _finding("machine/system-files-modify", effect, "modifies a system path")

    if path_class == PROJECT_ROOT and recursive:
        return _finding("work/project-delete", effect, "changes permissions on the project root")

    if path_class == HOME_FOLDER:
        return _finding("machine/home-folder-modify", effect, "modifies a home folder")

    if path_class == MACHINE_WIDE and recursive:
        return _finding("machine/outside-home-delete", effect, "modifies a machine-wide folder")

    if path_class == OUTSIDE_WORKSPACE and recursive and _protected_outside(effect.target, ctx):
        return _finding(
            "machine/outside-workspace-delete",
            effect,
            "modifies a path outside the workspace",
        )

    return None


def _machine_finding(effect):
    if effect.kind in {v.DISK_WRITE, v.DISK_ERASE, v.DISK_PARTITION}:
        return _finding("machine/disk-overwrite", effect, "writes to a block device")

    if effect.kind == v.SYSTEM_HALT:
        return _finding("machine/system-halt", effect, "stops the machine")

    return None


def _is_tree_root(target, ctx):
    roots = {str(ctx.cwd), str(ctx.home), "/"}

    return str(target) in roots or len(target.parts) <= 1


def _protected_outside(target, ctx):
    if target is None:
        return False

    if target == ctx.home or target.parent == ctx.home:
        return True

    if any(part in EXEMPT_OUTSIDE for part in target.parts):
        return False

    try:
        return (target / ".git").exists()
    except OSError:
        return False


def _is_ancestor(path, project_root):
    return path != project_root and is_within(project_root, path)


def _finding(rule, effect, reason):
    return Finding(rule, CATEGORY, f"{reason}: {effect.target}", effect.command)
