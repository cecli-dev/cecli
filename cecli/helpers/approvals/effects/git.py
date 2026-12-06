"""Effect handlers for destructive git commands."""

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from cecli.helpers.approvals.effects import paths
from cecli.helpers.approvals.effects.flags import parse
from cecli.helpers.approvals.effects.model import Effect, EvalContext
from cecli.helpers.approvals.effects.registry import handler
from cecli.helpers.approvals.effects.vocabulary import (
    GIT_CLEAN,
    GIT_CONFIG_WRITE,
    GIT_DISCARD,
    GIT_FORCE_PUSH,
    GIT_HISTORY_DESTROY,
    GIT_HISTORY_REWRITE,
    GIT_HOOK_WRITE,
    GIT_REF_DELETE,
    GIT_STASH_DELETE,
    SECRET_READ_KEY,
)
from cecli.helpers.approvals.shell.resolve import ResolvedCommand

PROTECTED_BRANCHES = {"main", "master"}
CONFIG_VALUE_FLAGS = ("--file", "--blob", "--type", "--default")
PUSH_VALUE_FLAGS = ("--repo", "--push-option", "--receive-pack", "--exec")
CONFIG_READ_FLAGS = (
    "--get",
    "--get-all",
    "--get-regexp",
    "--list",
    "-l",
    "--unset",
    "--unset-all",
    "--remove-section",
    "--rename-section",
)


@handler("git")
def git_handler(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Emit effects for destructive git subcommands."""
    options = _split_global_options(command.argv)
    repo_cwd = _resolve_cwd(options.cwd, command.cwd)
    emitter = _Emitter(command, repo_cwd, options.cwd is not None)
    aliases = _collect_aliases(options.configs)
    subcommand, args = _expand_alias(command.argv[options.index :], aliases)

    if not subcommand:
        return []

    _dispatch(subcommand, args, options.configs, emitter)
    return emitter.effects


def _dispatch(
    subcommand: str,
    args: List[str],
    configs: Sequence[str],
    emitter: "_Emitter",
) -> None:
    """Route a git subcommand to its effect handler."""
    if subcommand == "reset":
        _handle_reset(args, emitter)
    elif subcommand == "checkout":
        _handle_checkout(args, emitter)
    elif subcommand == "restore":
        _handle_restore(args, emitter)
    elif subcommand == "read-tree":
        _handle_read_tree(args, emitter)
    elif subcommand == "switch":
        _handle_switch(args, emitter)
    elif subcommand == "worktree":
        _handle_worktree(args, emitter)
    elif subcommand == "submodule":
        _handle_submodule(args, emitter)
    elif subcommand == "clean":
        _handle_clean(args, emitter)
    elif subcommand == "stash":
        _handle_stash(args, emitter)
    elif subcommand == "update-ref":
        _handle_update_ref(args, emitter)
    elif subcommand == "branch":
        _handle_branch(args, emitter)
    elif subcommand == "tag":
        _handle_tag(args, emitter)
    elif subcommand == "remote":
        _handle_remote(args, emitter)
    elif subcommand == "reflog":
        _handle_reflog(args, emitter)
    elif subcommand == "gc":
        _handle_gc(args, configs, emitter)
    elif subcommand == "prune":
        _handle_prune(args, emitter)
    elif subcommand == "repack":
        _handle_repack(args, emitter)
    elif subcommand == "filter-branch":
        emitter.add(GIT_HISTORY_DESTROY)
    elif subcommand == "filter-repo":
        _handle_filter_repo(args, emitter)
    elif subcommand == "rebase":
        _handle_rebase(args, emitter)
    elif subcommand == "push":
        _handle_push(args, emitter)

        for config in configs:
            key, separator, value = config.partition("=")

            if separator and key.endswith(".push") and value.strip().startswith("+"):
                emitter.add(GIT_FORCE_PUSH, config=key)
    elif subcommand == "config":
        _handle_config(args, emitter)
    elif subcommand == "add":
        _handle_add(args, emitter)
    elif subcommand == "cat-file":
        _handle_cat_file(args, emitter)


def _handle_reset(args: List[str], emitter: "_Emitter") -> None:
    if parse(args).has("--hard"):
        emitter.add(GIT_DISCARD, target=emitter.repo_cwd)


def _handle_checkout(args: List[str], emitter: "_Emitter") -> None:
    parsed = parse(
        args,
        value_flags=("--orphan", "--conflict"),
        short_value_flags=("-b", "-B"),
    )

    if parsed.has("--ours", "--theirs", "-f", "--force") or "." in parsed.operands:
        emitter.add(GIT_DISCARD, target=emitter.repo_cwd)


def _handle_restore(args: List[str], emitter: "_Emitter") -> None:
    parsed = parse(args, value_flags=("--source",), short_value_flags=("-s",))

    if "." in parsed.operands or parsed.has("--worktree", "--staged"):
        emitter.add(GIT_DISCARD, target=emitter.repo_cwd)


def _handle_read_tree(args: List[str], emitter: "_Emitter") -> None:
    parsed = parse(args)

    if parsed.has("-u") and parsed.has("--reset"):
        emitter.add(GIT_DISCARD, target=emitter.repo_cwd)


def _handle_switch(args: List[str], emitter: "_Emitter") -> None:
    if parse(args).has("--discard-changes"):
        emitter.add(GIT_DISCARD, target=emitter.repo_cwd)


def _handle_worktree(args: List[str], emitter: "_Emitter") -> None:
    if not args or args[0] != "remove":
        return

    if parse(args[1:]).has("-f", "--force"):
        emitter.add(GIT_DISCARD, target=emitter.repo_cwd)


def _handle_submodule(args: List[str], emitter: "_Emitter") -> None:
    if not args or args[0] != "deinit":
        return

    if parse(args[1:]).has("--force", "-f", "--all"):
        emitter.add(GIT_DISCARD, target=emitter.repo_cwd)


def _handle_clean(args: List[str], emitter: "_Emitter") -> None:
    parsed = parse(args, value_flags=("--exclude",), short_value_flags=("-e",))

    if not parsed.has("-f", "--force"):
        return

    if parsed.has("-n", "--dry-run"):
        return

    emitter.add(
        GIT_CLEAN,
        target=emitter.repo_cwd,
        force=True,
        dirs=parsed.has("-d"),
        ignored=parsed.has("-x", "-X"),
    )


def _handle_stash(args: List[str], emitter: "_Emitter") -> None:
    if not args:
        return

    if args[0] == "clear":
        emitter.add(GIT_STASH_DELETE, purge=True)
    elif args[0] == "drop":
        emitter.add(GIT_STASH_DELETE, purge=False)


def _handle_update_ref(args: List[str], emitter: "_Emitter") -> None:
    parsed = parse(args)

    if not parsed.has("-d", "--delete") or not parsed.operands:
        return

    ref = parsed.operands[0]

    if ref == "refs/stash":
        emitter.add(GIT_STASH_DELETE, purge=True)
    else:
        emitter.add(GIT_REF_DELETE, ref=ref)


def _handle_branch(args: List[str], emitter: "_Emitter") -> None:
    parsed = parse(args)

    if parsed.has("-d", "-D", "--delete") and parsed.operands:
        emitter.add(GIT_REF_DELETE, refs=list(parsed.operands), remote=parsed.has("-r"))


def _handle_tag(args: List[str], emitter: "_Emitter") -> None:
    parsed = parse(args)

    if parsed.has("-d", "--delete") and parsed.operands:
        emitter.add(GIT_REF_DELETE, refs=list(parsed.operands))


def _handle_remote(args: List[str], emitter: "_Emitter") -> None:
    if not args or args[0] not in {"remove", "rm"}:
        return

    emitter.add(GIT_REF_DELETE, remote=args[1] if len(args) > 1 else None)


def _handle_reflog(args: List[str], emitter: "_Emitter") -> None:
    if not args or args[0] != "expire":
        return

    if parse(args[1:]).has("-n", "--dry-run"):
        return

    emitter.add(GIT_HISTORY_DESTROY)


def _handle_gc(args: List[str], configs: Sequence[str], emitter: "_Emitter") -> None:
    parsed = parse(args, value_flags=("--prune",))
    prune_expire = parsed.value("--prune")

    if prune_expire is None:
        prune_expire = _config_value(configs, "gc.pruneexpire")

    if prune_expire and prune_expire.lower() == "now":
        emitter.add(GIT_HISTORY_DESTROY)


def _handle_prune(args: List[str], emitter: "_Emitter") -> None:
    if parse(args).has("-n", "--dry-run"):
        return

    emitter.add(GIT_HISTORY_DESTROY)


def _handle_repack(args: List[str], emitter: "_Emitter") -> None:
    parsed = parse(args)

    if not (parsed.has("-a", "-A") and parsed.has("-d")):
        return

    emitter.add(
        GIT_HISTORY_DESTROY,
        keep_unreachable=parsed.has("--keep-unreachable"),
        dry_run=parsed.has("-n", "--dry-run"),
    )


def _handle_filter_repo(args: List[str], emitter: "_Emitter") -> None:
    if parse(args).has("-f", "--force"):
        emitter.add(GIT_HISTORY_DESTROY)
    else:
        emitter.add(GIT_HISTORY_REWRITE)


def _handle_rebase(args: List[str], emitter: "_Emitter") -> None:
    if parse(args).has("-f", "--force"):
        emitter.add(GIT_HISTORY_REWRITE, force=True)


def _handle_push(args: List[str], emitter: "_Emitter") -> None:
    parsed = parse(args, value_flags=PUSH_VALUE_FLAGS, short_value_flags=("-o",))
    forced = parsed.has("-f", "--force", "--force-with-lease", "--mirror", "--delete")

    if not forced and not any(_is_force_refspec(item) for item in parsed.operands):
        return

    remote, refspecs = _split_push_targets(parsed.operands)
    attributes = {}

    if parsed.has("--force-with-lease"):
        attributes["leased"] = True

    if remote:
        attributes["remote"] = remote

    if refspecs:
        attributes["refspec"] = refspecs[0]

    if any(_is_protected_destination(item) for item in refspecs):
        attributes["protected_branch"] = True

    emitter.add(GIT_FORCE_PUSH, **attributes)


def _handle_config(args: List[str], emitter: "_Emitter") -> None:
    parsed = parse(args, value_flags=CONFIG_VALUE_FLAGS, short_value_flags=("-f",))

    if parsed.has(*CONFIG_READ_FLAGS) or not parsed.operands:
        return

    key = parsed.operands[0]
    value = parsed.operands[1] if len(parsed.operands) > 1 else None
    scope = "global" if parsed.has("--global") else "system" if parsed.has("--system") else "local"
    lowered = key.lower()
    shell = bool(value and value.startswith("!"))

    if lowered == "core.hookspath":
        emitter.add(GIT_HOOK_WRITE, key=key, value=value, scope=scope)
    elif lowered.startswith("filter."):
        emitter.add(GIT_CONFIG_WRITE, key=key, value=value, scope=scope)
    elif lowered.startswith("alias.") and (scope == "global" or shell):
        emitter.add(GIT_CONFIG_WRITE, key=key, value=value, scope=scope, shell=shell)


def _handle_add(args: List[str], emitter: "_Emitter") -> None:
    parsed = parse(args, value_flags=("--chmod", "--pathspec-from-file"))

    if parsed.has("-A", "--all"):
        emitter.add(SECRET_READ_KEY, stage_all=True, filtered=True)


def _handle_cat_file(args: List[str], emitter: "_Emitter") -> None:
    for operand in parse(args).operands:
        if ":" not in operand:
            continue

        ref_path = operand.split(":", 1)[1]

        if not ref_path:
            continue

        candidate = Path(ref_path)

        if paths.is_credential(candidate) or paths.is_env_file(candidate):
            emitter.add(SECRET_READ_KEY, ref_path=ref_path)


@dataclass
class _GlobalOptions:
    cwd: Optional[str] = None
    configs: List[str] = field(default_factory=list)
    index: int = 0


@dataclass
class _Emitter:
    command: ResolvedCommand
    repo_cwd: Path
    explicit_cwd: bool
    effects: List[Effect] = field(default_factory=list)

    def add(self, kind: str, target: Optional[Path] = None, **attributes) -> None:
        if self.explicit_cwd:
            attributes.setdefault("cwd", str(self.repo_cwd))

        text = self.command.source or " ".join(self.command.argv)
        effect = Effect(kind=kind, command=text, target=target, attributes=attributes)
        self.effects.append(effect)


def _split_global_options(argv: Sequence[str]) -> _GlobalOptions:
    """Collect ``git -C dir``/``git -c k=v`` and locate the subcommand."""
    options = _GlobalOptions()
    index = 1

    while index < len(argv):
        arg = argv[index]

        if arg == "-C" and index + 1 < len(argv):
            options.cwd = argv[index + 1]
            index += 2
            continue

        if arg == "-c" and index + 1 < len(argv):
            options.configs.append(argv[index + 1])
            index += 2
            continue

        if arg in {"--git-dir", "--work-tree", "--namespace", "--super-prefix"} and index + 1 < len(
            argv
        ):
            index += 2
            continue

        if arg.startswith(("--git-dir=", "--work-tree=", "--namespace=", "--super-prefix=")):
            index += 1
            continue

        if arg.startswith("-") and arg != "-":
            index += 1
            continue

        break

    options.index = index
    return options


def _collect_aliases(configs: Sequence[str]) -> Dict[str, str]:
    aliases: Dict[str, str] = {}

    for config in configs:
        key, separator, value = config.partition("=")

        if separator and key.lower().startswith("alias."):
            aliases[key.split(".", 1)[1]] = value

    return aliases


def _expand_alias(words: Sequence[str], aliases: Dict[str, str]) -> Tuple[str, List[str]]:
    """Return the subcommand/args after expanding ``-c alias.NAME=VALUE``."""
    if not words:
        return "", []

    subcommand = words[0]
    args = list(words[1:])
    depth = 0

    while subcommand in aliases and depth < 8:
        expansion = aliases[subcommand].split()

        if not expansion:
            break

        subcommand = expansion[0]
        args = expansion[1:] + args
        depth += 1

    return subcommand, args


def _resolve_cwd(value: Optional[str], base: Path) -> Path:
    if not value:
        return base

    path = Path(value)

    if not path.is_absolute():
        path = base / path

    try:
        return Path(os.path.normpath(str(path)))
    except ValueError:
        return base


def _config_value(configs: Sequence[str], name: str) -> Optional[str]:
    result = None

    for config in configs:
        key, separator, value = config.partition("=")

        if separator and key.lower() == name:
            result = value

    return result


def _is_force_refspec(operand: str) -> bool:
    """Whether a push operand forces an update via ``+`` or ``:``."""
    if operand.startswith("+"):
        return True

    if ":" not in operand or "://" in operand:
        return False

    head = operand.split(":", 1)[0]
    return "@" not in head


def _split_push_targets(operands: Sequence[str]) -> Tuple[Optional[str], List[str]]:
    if not operands:
        return None, []

    return operands[0], list(operands[1:])


def _is_protected_destination(refspec: str) -> bool:
    destination = refspec[1:] if refspec.startswith("+") else refspec

    if ":" in destination:
        destination = destination.split(":", 1)[1]

    destination = destination.rstrip("/")

    if not destination:
        return False

    return destination.rsplit("/", 1)[-1] in PROTECTED_BRANCHES
