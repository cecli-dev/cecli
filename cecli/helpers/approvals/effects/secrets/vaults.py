"""Vault, CLI token, and git credential secret handlers."""

from typing import List, Sequence

from cecli.helpers.approvals.effects import paths
from cecli.helpers.approvals.effects.model import Effect, EvalContext
from cecli.helpers.approvals.effects.registry import handler, handlers
from cecli.helpers.approvals.effects.secrets.common import (
    _chain,
    _finish,
    _previous_effects,
)
from cecli.helpers.approvals.effects.vocabulary import (
    SECRET_READ_ENV,
    SECRET_READ_KEY,
    SECRET_READ_TOKEN,
    SECRET_READ_VAULT,
)
from cecli.helpers.approvals.shell.resolve import ResolvedCommand


@_chain("gh")
def gh_handler(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """GitHub CLI token and credential helpers print secrets."""
    effects = _previous_effects(command, ctx)
    argv = command.argv[1:]

    if argv[:2] == ["auth", "token"]:
        effects.append(Effect(SECRET_READ_TOKEN, command.name, attributes={"service": "gh"}))
    elif argv[:3] == ["auth", "git-credential", "get"]:
        effects.append(Effect(SECRET_READ_TOKEN, command.name, attributes={"service": "gh"}))

    return _finish(effects)


@_chain("vault", "op", "aws", "kubectl", "gcloud")
def vault_handler(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Secret-manager reads return vault material."""
    effects = _previous_effects(command, ctx)

    if _reads_vault(command.argv):
        effects.append(
            Effect(SECRET_READ_VAULT, command.name, attributes={"service": command.name})
        )

    return _finish(effects)


_GIT_HANDLER = handlers().get("git")


@handler("git")
def git_secret_handler(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Preserve the git handler and flag credential helper lookups."""
    effects = []

    if _GIT_HANDLER is not None:
        effects.extend(_GIT_HANDLER(command, ctx) or [])

    argv = command.argv[1:]

    if argv[:1] == ["credential"] and argv[1:2] in (["get"], ["fill"]):
        effects.append(Effect(SECRET_READ_TOKEN, command.name, attributes={"service": "git"}))

    if argv[:1] == ["show"] and len(argv) > 1 and ":" in argv[1]:
        ref_path = argv[1].split(":", 1)[1]
        path = paths.resolve_path(ref_path, command.cwd, ctx)

        if path is not None and (paths.is_env_file(path) or paths.is_credential(path)):
            kind = SECRET_READ_ENV if paths.is_env_file(path) else SECRET_READ_KEY
            effects.append(Effect(kind, command.name, target=path, attributes={"git_object": True}))

    if argv[:1] == ["commit"] and "-F" in argv:
        index = argv.index("-F")

        if index + 1 < len(argv):
            path = paths.resolve_path(argv[index + 1], command.cwd, ctx)

            if path is not None and paths.is_env_file(path):
                effects.append(Effect(SECRET_READ_ENV, command.name, target=path))

    return _finish(effects)


def _reads_vault(argv: Sequence[str]) -> bool:
    name = argv[0] if argv else ""

    if name == "vault":
        return argv[1:3] in (["kv", "get"], ["kv", "list"])

    if name == "op":
        return argv[1:2] == ["read"]

    if name == "aws":
        if argv[1:3] == ["ssm", "get-parameter"]:
            return "--with-decryption" in argv

        return argv[1:3] == ["secretsmanager", "get-secret-value"]

    if name == "kubectl":
        return argv[1:2] == ["get"] and argv[2:3] in (["secret"], ["secrets"])

    if name == "gcloud":
        return argv[1:4] == ["secrets", "versions", "access"]

    return False
