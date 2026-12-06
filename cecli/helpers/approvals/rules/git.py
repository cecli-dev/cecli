"""Destructive local git operations."""

from cecli.helpers.approvals.effects import vocabulary as v
from cecli.helpers.approvals.effects.model import Finding

CATEGORY = "git"


def evaluate(commands, effects, pipelines, ctx):
    findings = []

    for effect in effects:
        if effect.kind == v.GIT_DISCARD:
            findings.append(_finding("work/changes-discard", effect, "discards uncommitted work"))
        elif effect.kind == v.GIT_CLEAN and effect.get("force") and not effect.get("dry_run"):
            findings.append(_finding("work/untracked-clean", effect, "deletes untracked files"))
        elif effect.kind == v.GIT_STASH_DELETE and effect.get("purge"):
            findings.append(_finding("work/stash-clear", effect, "deletes saved stashes"))
        elif effect.kind == v.GIT_HISTORY_DESTROY and not effect.get("dry_run"):
            findings.append(_finding("work/history-destroy", effect, "destroys local history"))
        elif effect.kind in {
            v.FS_DELETE,
            v.FS_WRITE,
            v.FS_CHMOD,
            v.FS_MOVE,
            v.FS_COPY,
            v.FS_TRUNCATE,
        }:
            finding = _git_metadata_finding(effect)

            if finding is not None:
                findings.append(finding)

    return findings


def _git_metadata_finding(effect):
    targets = [effect.target]
    destination = effect.get("destination")

    if destination:
        targets.append(destination)

    for target in targets:
        if target is None:
            continue

        parts = getattr(target, "parts", ())
        git_index = next(
            (index for index, part in enumerate(parts) if part == ".git" or part.endswith(".git")),
            None,
        )

        if git_index is None:
            continue

        relative = parts[git_index + 1 :]

        if not relative:
            return _finding("work/git-internals-modify", effect, "modifies .git itself")

        if relative[0] in {"hooks", "index", "index.lock"}:
            continue

        return _finding("work/git-internals-modify", effect, "modifies git internals")

    return None


def _finding(rule, effect, reason):
    return Finding(rule, CATEGORY, f"{reason}: {effect.target or effect.command}", effect.command)
