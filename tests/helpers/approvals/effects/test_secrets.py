"""Tests for secret-read and credential-write effect handlers."""

from pathlib import Path

import pytest

from cecli.helpers.approvals.effects.model import EvalContext
from cecli.helpers.approvals.effects.secrets import (
    echo_handler,
    gh_handler,
    git_secret_handler,
    ln_handler,
    printenv_handler,
    secret_read_handler,
    set_handler,
    tee_handler,
    vault_handler,
)
from cecli.helpers.approvals.effects.vocabulary import (
    FS_WRITE,
    SECRET_READ_ENV,
    SECRET_READ_KEY,
    SECRET_READ_TOKEN,
    SECRET_READ_VAULT,
)
from cecli.helpers.approvals.shell.ast import Redirect, Word
from cecli.helpers.approvals.shell.resolve import ResolvedCommand

CWD = Path("/home/user/project")
HOME = Path("/home/user")


def run(handler, argv, words=None, redirects=None, cwd=CWD):
    command = ResolvedCommand(
        argv=list(argv),
        words=list(words or []),
        raw_words=[],
        cwd=cwd,
        redirects=list(redirects or []),
    )
    ctx = EvalContext(cwd=cwd, home=HOME, project_root=CWD)
    return handler(command, ctx)


def read(argv):
    return run(secret_read_handler, argv)


def kinds(effects):
    return [effect.kind for effect in effects]


def test_cat_env_file():
    effects = read(["cat", ".env"])

    assert kinds(effects) == [SECRET_READ_ENV]
    assert effects[0].target == CWD / ".env"


def test_cat_credential_file():
    effects = read(["cat", "~/.ssh/id_rsa"])

    assert kinds(effects) == [SECRET_READ_KEY]
    assert effects[0].target == HOME / ".ssh" / "id_rsa"


def test_cat_non_secret():
    assert read(["cat", "README.md"]) == []


def test_env_samples_are_skipped():
    assert read(["cat", ".env.example"]) == []
    assert read(["cat", ".env.sample"]) == []


@pytest.mark.parametrize(
    "argv",
    [
        ["head", "-n5", ".env"],
        ["tail", "-n", "5", ".env"],
        ["grep", "TOKEN", ".env"],
        ["egrep", "-e", "TOKEN", ".env"],
        ["awk", "{print}", ".env"],
        ["sed", "-n", "1p", ".env"],
        ["strings", ".env"],
        ["od", "-c", ".env"],
        ["base64", ".env"],
        ["cut", "-d=", "-f1", ".env"],
        ["sort", ".env"],
        ["uniq", ".env"],
        ["more", ".env"],
        ["less", ".env"],
    ],
)
def test_common_readers_honour_option_values(argv):
    effects = read(argv)

    assert kinds(effects) == [SECRET_READ_ENV]
    assert effects[0].target == CWD / ".env"


def test_date_file_option():
    assert kinds(read(["date", "--file", ".env"])) == [SECRET_READ_ENV]
    assert kinds(read(["date", "-f", ".env"])) == [SECRET_READ_ENV]


def test_tar_files_from_forms():
    assert kinds(read(["tar", "-cf", "out.tar", "--files-from", ".env"])) == [SECRET_READ_ENV]
    assert kinds(read(["tar", "-cf", "out.tar", "--files-from=.env"])) == [SECRET_READ_ENV]
    assert kinds(read(["tar", "-cf", "out.tar", "-T", ".env"])) == [SECRET_READ_ENV]


def test_tar_archive_argument_is_not_read():
    effects = read(["tar", "-cf", ".env", "notes.txt"])

    assert SECRET_READ_ENV not in kinds(effects)
    assert SECRET_READ_KEY not in kinds(effects)


def test_zip_reads_members_but_not_archive():
    effects = read(["zip", "bundle.zip", ".env"])

    assert SECRET_READ_ENV in kinds(effects)
    targets = [effect.target for effect in effects if effect.kind == SECRET_READ_ENV]
    assert targets == [CWD / ".env"]


def test_cp_reads_source():
    effects = read(["cp", ".env", "backup.env"])

    assert SECRET_READ_ENV in kinds(effects)


def test_printenv_bare_dumps_environment():
    effects = run(printenv_handler, ["printenv"])

    assert kinds(effects) == [SECRET_READ_ENV]
    assert effects[0].get("all_env") is True


def test_printenv_secret_name():
    effects = run(printenv_handler, ["printenv", "GITHUB_TOKEN"])

    assert kinds(effects) == [SECRET_READ_ENV]
    assert effects[0].get("name") == "GITHUB_TOKEN"


def test_printenv_non_secret_name():
    assert run(printenv_handler, ["printenv", "HOME"]) == []


def test_echo_expanded_secret_variable():
    words = [
        Word(raw="echo", value="echo"),
        Word(raw="$GITHUB_TOKEN", value="$GITHUB_TOKEN", dynamic=True),
    ]
    effects = run(echo_handler, ["echo", "$GITHUB_TOKEN"], words=words)

    assert kinds(effects) == [SECRET_READ_ENV]
    assert effects[0].get("name") == "GITHUB_TOKEN"


def test_echo_expanded_benign_variable():
    words = [Word(raw="echo", value="echo"), Word(raw="$HOME", value="$HOME", dynamic=True)]

    assert run(echo_handler, ["echo", "$HOME"], words=words) == []


def test_tee_writes_credential():
    effects = run(tee_handler, ["tee", ".env"])

    assert kinds(effects) == [FS_WRITE]
    assert effects[0].target == CWD / ".env"
    assert effects[0].get("credential") is True


def test_redirect_to_credential_is_a_write():
    redirects = [Redirect(op=">", target=Word(raw=".env", value=".env"))]
    words = [Word(raw="echo", value="echo"), Word(raw="hello", value="hello")]
    effects = run(echo_handler, ["echo", "hello"], words=words, redirects=redirects)

    assert kinds(effects) == [FS_WRITE]
    assert effects[0].target == CWD / ".env"
    assert effects[0].get("credential") is True


def test_set_xtrace_reads_environment():
    effects = run(set_handler, ["set", "-x"])

    assert kinds(effects) == [SECRET_READ_ENV]
    assert effects[0].get("trace") is True


def test_set_without_xtrace():
    assert run(set_handler, ["set", "+x"]) == []


def test_symlink_to_credential_is_an_alias():
    effects = run(ln_handler, ["ln", "-s", "~/.ssh/id_rsa", "alias"])

    aliases = [effect for effect in effects if effect.kind == SECRET_READ_KEY]
    assert len(aliases) == 1
    assert aliases[0].target == HOME / ".ssh" / "id_rsa"
    assert aliases[0].get("symlink_alias") is True


def test_gh_auth_token():
    assert kinds(run(gh_handler, ["gh", "auth", "token"])) == [SECRET_READ_TOKEN]


def test_gh_git_credential_get():
    assert kinds(run(gh_handler, ["gh", "auth", "git-credential", "get"])) == [SECRET_READ_TOKEN]


def test_git_credential_fill():
    assert kinds(run(git_secret_handler, ["git", "credential", "fill"])) == [SECRET_READ_TOKEN]


@pytest.mark.parametrize(
    "argv",
    [
        ["vault", "kv", "get", "secret/app"],
        ["vault", "kv", "list", "secret"],
        ["op", "read", "op://vault/item"],
        ["aws", "ssm", "get-parameter", "--with-decryption", "--name", "x"],
        ["aws", "secretsmanager", "get-secret-value", "--secret-id", "x"],
        ["kubectl", "get", "secret", "app"],
        ["gcloud", "secrets", "versions", "access", "latest"],
    ],
)
def test_secret_manager_reads(argv):
    assert kinds(run(vault_handler, argv)) == [SECRET_READ_VAULT]


def test_ssm_without_decryption_is_not_a_secret_read():
    assert run(vault_handler, ["aws", "ssm", "get-parameter", "--name", "x"]) == []
