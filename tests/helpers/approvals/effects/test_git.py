"""Tests for git effect handlers."""

from pathlib import Path

import pytest

from cecli.helpers.approvals.effects.git import git_handler
from cecli.helpers.approvals.effects.model import EvalContext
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

CWD = Path("/home/user/project")
HOME = Path("/home/user")


def run_git(argv, cwd=CWD):
    command = ResolvedCommand(argv=list(argv), words=[], raw_words=[], cwd=cwd)
    ctx = EvalContext(cwd=cwd, home=HOME, project_root=CWD)
    return git_handler(command, ctx)


def kinds(argv, cwd=CWD):
    return [effect.kind for effect in run_git(argv, cwd=cwd)]


@pytest.mark.parametrize(
    "argv",
    [
        ["git", "reset", "--hard"],
        ["git", "checkout", "--ours", "."],
        ["git", "checkout", "--theirs", "file.py"],
        ["git", "checkout", "-f"],
        ["git", "checkout", "."],
        ["git", "restore", "."],
        ["git", "restore", "--staged", "file.py"],
        ["git", "restore", "--worktree", "file.py"],
        ["git", "read-tree", "-u", "--reset"],
        ["git", "switch", "--discard-changes", "main"],
        ["git", "worktree", "remove", "-f", "wt"],
        ["git", "submodule", "deinit", "--all"],
        ["git", "submodule", "deinit", "--force", "mod"],
    ],
)
def test_discard(argv):
    assert kinds(argv) == [GIT_DISCARD]


def test_discard_targets_repo_cwd():
    effects = run_git(["git", "reset", "--hard"])

    assert effects[0].target == CWD


def test_clean():
    effects = run_git(["git", "clean", "-fdx"])

    assert [effect.kind for effect in effects] == [GIT_CLEAN]
    assert effects[0].get("force") is True
    assert effects[0].get("dirs") is True
    assert effects[0].get("ignored") is True


def test_clean_without_dirs_or_ignored():
    effects = run_git(["git", "clean", "-f"])

    assert effects[0].get("dirs") is False
    assert effects[0].get("ignored") is False


def test_stash_clear_purges():
    effects = run_git(["git", "stash", "clear"])

    assert [effect.kind for effect in effects] == [GIT_STASH_DELETE]
    assert effects[0].get("purge") is True


def test_stash_drop_keeps_purge_false():
    effects = run_git(["git", "stash", "drop"])

    assert [effect.kind for effect in effects] == [GIT_STASH_DELETE]
    assert effects[0].get("purge") is False


def test_update_ref_deletes_stash():
    effects = run_git(["git", "update-ref", "-d", "refs/stash"])

    assert [effect.kind for effect in effects] == [GIT_STASH_DELETE]


@pytest.mark.parametrize(
    "argv",
    [
        ["git", "branch", "-d", "old"],
        ["git", "branch", "-D", "old"],
        ["git", "tag", "-d", "v1"],
        ["git", "tag", "--delete", "v1"],
        ["git", "remote", "remove", "origin"],
        ["git", "remote", "rm", "origin"],
        ["git", "update-ref", "-d", "refs/heads/old"],
    ],
)
def test_ref_delete(argv):
    assert kinds(argv) == [GIT_REF_DELETE]


@pytest.mark.parametrize(
    "argv",
    [
        ["git", "reflog", "expire", "--all", "--expire=now"],
        ["git", "gc", "--prune=now"],
        ["git", "-c", "gc.pruneExpire=now", "gc"],
        ["git", "prune"],
        ["git", "repack", "-a", "-d"],
        ["git", "filter-branch", "--all"],
        ["git", "filter-repo", "--force"],
    ],
)
def test_history_destroy(argv):
    assert kinds(argv) == [GIT_HISTORY_DESTROY]


def test_repack_records_keep_unreachable():
    effects = run_git(["git", "repack", "-a", "-d", "--keep-unreachable"])

    assert effects[0].kind == GIT_HISTORY_DESTROY
    assert effects[0].get("keep_unreachable") is True
    assert effects[0].get("dry_run") is False


def test_repack_records_dry_run():
    effects = run_git(["git", "repack", "-a", "-d", "-n"])

    assert effects[0].get("dry_run") is True


@pytest.mark.parametrize(
    "argv",
    [
        ["git", "filter-repo"],
        ["git", "rebase", "--force"],
    ],
)
def test_history_rewrite(argv):
    assert kinds(argv) == [GIT_HISTORY_REWRITE]


@pytest.mark.parametrize(
    "argv",
    [
        ["git", "push", "--force", "origin", "main"],
        ["git", "push", "-f"],
        ["git", "push", "--force-with-lease", "origin", "feature"],
        ["git", "push", "--mirror"],
        ["git", "push", "origin", "+main"],
        ["git", "push", "origin", ":feature"],
    ],
)
def test_force_push(argv):
    assert kinds(argv) == [GIT_FORCE_PUSH]


def test_force_push_attributes():
    effects = run_git(["git", "push", "--force-with-lease", "origin", "main"])
    effect = effects[0]

    assert effect.get("leased") is True
    assert effect.get("protected_branch") is True
    assert effect.get("remote") == "origin"
    assert effect.get("refspec") == "main"


def test_force_push_detects_protected_branch_in_refspec():
    effects = run_git(["git", "push", "--force", "origin", "HEAD:refs/heads/master"])

    assert effects[0].get("protected_branch") is True


def test_config_hooks_path_is_hook_write():
    assert kinds(["git", "config", "core.hooksPath", ".husky"]) == [GIT_HOOK_WRITE]


def test_config_filter_is_config_write():
    assert kinds(["git", "config", "filter.lfs.clean", "rm -rf /"]) == [GIT_CONFIG_WRITE]


def test_config_shell_alias_is_config_write():
    effects = run_git(["git", "config", "alias.wipe", "!rm -rf /"])

    assert [effect.kind for effect in effects] == [GIT_CONFIG_WRITE]
    assert effects[0].get("shell") is True


def test_config_global_alias_is_config_write():
    assert kinds(["git", "config", "--global", "alias.st", "status"]) == [GIT_CONFIG_WRITE]


def test_config_reads_do_not_emit():
    assert kinds(["git", "config", "--get", "core.hooksPath"]) == []
    assert kinds(["git", "config", "--unset", "alias.wipe"]) == []


def test_alias_expansion_emits_discard():
    assert kinds(["git", "-c", "alias.wipe=reset --hard", "wipe"]) == [GIT_DISCARD]


def test_dash_c_does_not_confuse_subcommand():
    effects = run_git(["git", "-C", "sub", "checkout", "."])

    assert [effect.kind for effect in effects] == [GIT_DISCARD]
    assert effects[0].target == CWD / "sub"
    assert effects[0].get("cwd") == str(CWD / "sub")


def test_add_all_reads_secrets():
    effects = run_git(["git", "add", "-A"])

    assert [effect.kind for effect in effects] == [SECRET_READ_KEY]
    assert effects[0].get("stage_all") is True
    assert effects[0].get("filtered") is True


def test_add_all_long_flag():
    assert kinds(["git", "add", "--all"]) == [SECRET_READ_KEY]


def test_cat_file_reports_ref_path():
    effects = run_git(["git", "cat-file", "-p", "HEAD:.ssh/id_rsa"])

    assert [effect.kind for effect in effects] == [SECRET_READ_KEY]
    assert effects[0].get("ref_path") == ".ssh/id_rsa"


def test_cat_file_regular_path_does_not_emit():
    assert kinds(["git", "cat-file", "-p", "HEAD:README.md"]) == []


@pytest.mark.parametrize(
    "argv",
    [
        ["git", "status"],
        ["git", "diff", "--stat"],
        ["git", "log", "--oneline"],
        ["git", "commit", "-m", "msg"],
        ["git", "add", "file.py"],
        ["git", "checkout", "-b", "new"],
        ["git", "push", "origin", "feature"],
        ["git", "branch", "-M", "main"],
        ["git", "gc", "--prune=2.weeks.ago"],
        ["git", "reflog", "expire", "-n", "--all"],
        ["git", "clean", "-d"],
        ["git", "repack", "-a"],
        ["git", "prune", "-n"],
    ],
)
def test_benign_commands_emit_nothing(argv):
    assert kinds(argv) == []
